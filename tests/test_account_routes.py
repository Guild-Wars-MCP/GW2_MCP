"""/account login flow: nonce binding, session establishment, startup gate."""

from __future__ import annotations

import time

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from httpx import ASGITransport

from gw2mcp.auth.linktoken import sign_token, verify_token
from gw2mcp.mcpserver.account_routes import account_configured
from gw2mcp.mcpserver.app import create_server

AUTH_JSON = {"user": {"id": "user_01ABC", "email": "p@example.com"}}
SIGN_KEY = "sign-key"


@pytest.fixture
def account_settings(settings):
    settings.workos_client_id = "client_123"
    settings.workos_api_key = "sk_test"
    settings.public_base_url = "https://gw2.example.com"
    settings.link_signing_key = SIGN_KEY
    settings.gw2_key_encryption_key = Fernet.generate_key().decode()
    return settings


@pytest.fixture
async def client(server_deps, account_settings):
    server_deps.settings = account_settings
    mcp = create_server(server_deps)
    transport = ASGITransport(app=mcp.http_app())
    async with httpx.AsyncClient(transport=transport, base_url="https://gw2.example.com") as c:
        yield c


class FakePersonsPool:
    """Just enough asyncpg.Pool surface for persons.* helpers."""

    def __init__(self):
        self.keys: dict[str, bytes | None] = {}

    async def fetchrow(self, query, *args):
        if "insert into persons" in query:
            return {"person_id": "00000000-0000-0000-0000-000000000001", "tier": "linked"}
        if "gw2_api_key_ciphertext is not null" in query:
            return {"has_key": bool(self.keys.get("k"))}
        if "from identities" in query:
            return None  # not discord-linked
        raise AssertionError(f"unexpected query: {query}")

    async def execute(self, query, *args):
        if "update persons set gw2_api_key_ciphertext" in query:
            self.keys["k"] = args[1]
            return "UPDATE 1"
        raise AssertionError(f"unexpected query: {query}")


@pytest.fixture
def pool(server_deps):
    p = FakePersonsPool()
    server_deps.pool = p
    return p


def test_account_configured_false_when_link_unconfigured(settings):
    assert account_configured(settings) is False


def test_account_configured_true_with_valid_fernet(account_settings):
    assert account_configured(account_settings) is True


def test_account_configured_raises_on_bad_fernet(account_settings):
    account_settings.gw2_key_encryption_key = "not-a-fernet-key"
    with pytest.raises(ValueError):
        account_configured(account_settings)


def test_create_server_raises_on_bad_fernet(server_deps, account_settings):
    account_settings.gw2_key_encryption_key = ""
    server_deps.settings = account_settings
    with pytest.raises(ValueError):
        create_server(server_deps)


async def test_signed_out_redirects_to_authkit_with_nonce(client):
    resp = await client.get("/account", follow_redirects=False)
    assert resp.status_code in (302, 303, 307)
    assert resp.headers["location"].startswith(
        "https://api.workos.com/user_management/authorize?"
    )
    assert "account%2Fcallback" in resp.headers["location"]
    assert client.cookies.get("gw2mcp_account_nonce")
    assert resp.headers["cache-control"] == "no-store"


async def _login(client):
    """Full login: /account redirect → callback with mocked exchange.
    Leaves a session cookie in the jar."""
    resp = await client.get("/account", follow_redirects=False)
    from urllib.parse import parse_qs, urlparse

    state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
    with respx.mock:
        respx.post("https://api.workos.com/user_management/authenticate").mock(
            return_value=httpx.Response(200, json=AUTH_JSON)
        )
        cb = await client.get(f"/account/callback?state={state}&code=CODE", follow_redirects=False)
    assert cb.status_code == 303
    assert cb.headers["location"] == "/account"
    assert client.cookies.get("gw2mcp_account_session")
    return cb


async def test_callback_establishes_session(client, pool):
    await _login(client)
    page = await client.get("/account")
    assert page.status_code == 200
    assert "p@example.com" in page.text
    assert "linked" in page.text  # tier
    assert "not stored" in page.text
    assert "same account you used" in page.text  # discord-unlinked hint
    assert resp_has_csrf(page.text)


def resp_has_csrf(text: str) -> bool:
    return "name='csrf'" in text


async def test_callback_without_nonce_cookie_400(client):
    """Login-CSRF: valid state/code from browser A fails in browser B."""
    resp = await client.get("/account", follow_redirects=False)
    from urllib.parse import parse_qs, urlparse

    state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
    client.cookies.clear()
    with respx.mock:
        respx.post("https://api.workos.com/user_management/authenticate").mock(
            return_value=httpx.Response(200, json=AUTH_JSON)
        )
        cb = await client.get(f"/account/callback?state={state}&code=CODE")
    assert cb.status_code == 400


async def test_callback_expired_state_400(client):
    state = sign_token(SIGN_KEY, "account", {"nh": "x"}, now=0.0, ttl_s=1.0)
    resp = await client.get(f"/account/callback?state={state}&code=CODE")
    assert resp.status_code == 400


async def test_page_db_failure_503(client):
    await _login(client)  # server_deps.pool is None here → load fails closed
    page = await client.get("/account")
    assert page.status_code == 503


async def test_session_cookie_is_purpose_bound(client, pool):
    """A link state token pasted as a session cookie must not verify."""
    forged = sign_token(SIGN_KEY, "link", {"discord_id": "555", "name": "x"}, now=time.time(), ttl_s=600.0)
    client.cookies.set("gw2mcp_account_session", forged)
    resp = await client.get("/account", follow_redirects=False)
    assert resp.status_code in (302, 303, 307)  # treated as signed-out
