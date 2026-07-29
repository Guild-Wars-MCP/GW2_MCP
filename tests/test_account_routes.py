"""/account login flow: nonce binding, session establishment, startup gate."""

from __future__ import annotations

import contextlib
import re
import time

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from fastmcp import Client
from fastmcp.exceptions import ToolError
from httpx import ASGITransport

from gw2mcp.auth.crypto import encrypt_gw2_key
from gw2mcp.auth.linktoken import sign_token
from gw2mcp.mcpserver import account_routes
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
    async with httpx.AsyncClient(
        transport=transport, base_url="https://gw2.example.com"
    ) as c:
        yield c


class FakePersonsPool:
    """Just enough asyncpg.Pool surface for persons.* helpers, including the
    acquire()/transaction()/fetch() shape delete_person_data needs."""

    PERSON_ID = "00000000-0000-0000-0000-000000000001"

    def __init__(self):
        self.keys: dict[str, bytes | None] = {}
        self.deleted = False  # True once delete_person_data's DELETE actually hit

    async def fetchrow(self, query, *args):
        if "insert into persons" in query:
            if self.deleted:
                # get_or_create_by_workos_id must never be the lookup on the
                # delete route — that would resurrect a person row for an
                # already-deleted account. See test_delete_confirmed_is_idempotent.
                raise AssertionError(
                    "route must not recreate a deleted person via "
                    "get_or_create_by_workos_id"
                )
            return {"person_id": self.PERSON_ID, "tier": "linked"}
        if "select person_id, tier from persons where workos_user_id" in query:
            if self.deleted:
                return None
            return {"person_id": self.PERSON_ID, "tier": "linked"}
        if "gw2_api_key_ciphertext as ciphertext" in query:
            return {"ciphertext": self.keys.get("k")}
        if "gw2_api_key_ciphertext is not null" in query:
            return {"has_key": bool(self.keys.get("k"))}
        if "from identities" in query:
            return None  # not discord-linked
        raise AssertionError(f"unexpected query: {query}")

    async def execute(self, query, *args):
        if "update persons set gw2_api_key_ciphertext" in query:
            self.keys["k"] = args[1]
            return "UPDATE 1"
        if "update run_traces set person_id = null" in query:
            return "UPDATE 0"  # no traces modeled; delete_person_data still runs
        if "delete from mcp_tool_calls where person_id" in query:
            return "DELETE 0"
        if "delete from persons where person_id" in query:
            if self.deleted:
                return "DELETE 0"
            self.deleted = True
            self.keys["k"] = None
            return "DELETE 1"
        raise AssertionError(f"unexpected query: {query}")

    def transaction(self):
        return contextlib.nullcontext()

    @contextlib.asynccontextmanager
    async def acquire(self):
        yield self

    async def fetch(self, query, *args):
        if "select external_id from identities where provider = 'discord'" in query:
            return []  # no discord link modeled for these tests
        raise AssertionError(f"unexpected fetch query: {query}")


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
        cb = await client.get(
            f"/account/callback?state={state}&code=CODE", follow_redirects=False
        )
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


async def test_callback_oversized_code_400_no_exchange_call(client, monkeypatch):
    """Credible-challenge C7: an over-length `code` must be rejected by the
    length bound alone, before the WorkOS code-exchange HTTP call."""
    called = []

    async def fake_exchange(http, s, code):
        called.append(code)
        raise AssertionError("exchange_code must not be called for an oversized code")

    monkeypatch.setattr(account_routes, "exchange_code", fake_exchange)
    resp = await client.get("/account", follow_redirects=False)
    from urllib.parse import parse_qs, urlparse

    state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
    oversized_code = "x" * 3000
    cb = await client.get(f"/account/callback?state={state}&code={oversized_code}")
    assert cb.status_code == 400
    assert called == []


async def test_page_db_failure_503(client):
    await _login(client)  # server_deps.pool is None here → load fails closed
    page = await client.get("/account")
    assert page.status_code == 503


async def test_session_cookie_is_purpose_bound(client, pool):
    """A link state token pasted as a session cookie must not verify."""
    forged = sign_token(
        SIGN_KEY,
        "link",
        {"discord_id": "555", "name": "x"},
        now=time.time(),
        ttl_s=600.0,
    )
    client.cookies.set("gw2mcp_account_session", forged)
    resp = await client.get("/account", follow_redirects=False)
    assert resp.status_code in (302, 303, 307)  # treated as signed-out


def _csrf_from(text: str) -> str:
    match = re.search(r"name='csrf' value='([^']+)'", text)
    assert match, text
    return match.group(1)


TOKENINFO = "https://api.guildwars2.com/v2/tokeninfo"
GOOD_KEY = "ABCD1234-0000-0000-0000-000000000000"
TOKENINFO_JSON = {
    "id": "x",
    "name": "my-mcp-key",
    "permissions": ["account", "wallet", "bogus"],
}


async def _login_and_get_csrf(client, pool):
    await _login(client)
    page = await client.get("/account")
    return _csrf_from(page.text)


async def test_save_happy_path_prg_and_flash(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    with respx.mock:
        route = respx.get(TOKENINFO).mock(
            return_value=httpx.Response(200, json=TOKENINFO_JSON)
        )
        resp = await client.post(
            "/account/key",
            data={"csrf": csrf, "action": "save", "key": GOOD_KEY},
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/account"
    assert GOOD_KEY not in resp.text
    # key travelled in the Authorization header, not the URL
    sent = route.calls[0].request
    assert sent.headers["authorization"] == f"Bearer {GOOD_KEY}"
    assert "access_token" not in str(sent.url)
    assert pool.keys.get("k")  # ciphertext stored
    page = await client.get("/account")
    assert "my-mcp-key" in page.text
    assert "account, wallet" in page.text
    assert "bogus" not in page.text  # unknown permission dropped
    assert GOOD_KEY not in page.text
    again = await client.get("/account")
    assert "my-mcp-key" not in again.text  # flash consumed


async def test_save_rejected_key_400_nothing_stored(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    with respx.mock:
        respx.get(TOKENINFO).mock(
            return_value=httpx.Response(401, json={"text": "Invalid access token"})
        )
        resp = await client.post(
            "/account/key", data={"csrf": csrf, "action": "save", "key": "typo-key"}
        )
    assert resp.status_code == 400
    assert "rejected" in resp.text
    assert "typo-key" not in resp.text  # never echo the key
    assert not pool.keys.get("k")


async def test_save_oversized_key_rejected_same_copy_no_tokeninfo_call(client, pool):
    """Credible-challenge C7: an over-length key must get the same 'Key
    rejected' copy as a real tokeninfo rejection (no oracle distinguishing
    too-long from invalid), and must never reach the GW2 API."""
    csrf = await _login_and_get_csrf(client, pool)
    with respx.mock:
        route = respx.get(TOKENINFO).mock(
            return_value=httpx.Response(200, json=TOKENINFO_JSON)
        )
        resp = await client.post(
            "/account/key",
            data={"csrf": csrf, "action": "save", "key": "A" * 200},
        )
    assert resp.status_code == 400
    assert "rejected" in resp.text
    assert "check for typos" in resp.text
    assert route.call_count == 0
    assert not pool.keys.get("k")


async def test_save_tokeninfo_network_failure_503(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    with respx.mock:
        respx.get(TOKENINFO).mock(side_effect=httpx.ConnectError("down"))
        resp = await client.post(
            "/account/key", data={"csrf": csrf, "action": "save", "key": GOOD_KEY}
        )
    assert resp.status_code == 503
    assert not pool.keys.get("k")


async def test_clear_key(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    pool.keys["k"] = b"old-ciphertext"
    resp = await client.post(
        "/account/key", data={"csrf": csrf, "action": "clear"}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert pool.keys["k"] is None


async def test_post_without_session_400(client, pool):
    resp = await client.post("/account/key", data={"csrf": "x", "action": "clear"})
    assert resp.status_code == 400


async def test_post_missing_csrf_403(client, pool):
    await _login_and_get_csrf(client, pool)
    resp = await client.post("/account/key", data={"action": "clear"})
    assert resp.status_code == 403


async def test_csrf_from_other_session_of_same_user_403(client, pool):
    """Session binding, not just user binding: a CSRF token minted for a
    different jti of the same WorkOS user must fail."""
    await _login_and_get_csrf(client, pool)
    foreign = sign_token(
        SIGN_KEY,
        "account-csrf",
        {"jti": "some-other-session"},
        now=time.time(),
        ttl_s=1800.0,
    )
    resp = await client.post("/account/key", data={"csrf": foreign, "action": "clear"})
    assert resp.status_code == 403


async def test_post_bad_origin_403(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    resp = await client.post(
        "/account/key",
        data={"csrf": csrf, "action": "clear"},
        headers={"origin": "https://evil.example.com"},
    )
    assert resp.status_code == 403


async def test_xss_key_name_rendered_inert(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    evil = {"id": "x", "name": "<script>alert(1)</script>", "permissions": ["account"]}
    with respx.mock:
        respx.get(TOKENINFO).mock(return_value=httpx.Response(200, json=evil))
        await client.post(
            "/account/key",
            data={"csrf": csrf, "action": "save", "key": GOOD_KEY},
            follow_redirects=False,
        )
    page = await client.get("/account")
    assert "<script>" not in page.text
    assert "&lt;script&gt;" in page.text


async def test_account_page_shows_delete_form(client, pool):
    await _login(client)
    page = await client.get("/account")
    assert "Delete account data" in page.text
    assert "action='/account/delete'" in page.text
    assert resp_has_csrf(page.text)


async def test_delete_without_confirm_shows_confirmation_and_deletes_nothing(
    client, pool
):
    csrf = await _login_and_get_csrf(client, pool)
    resp = await client.post("/account/delete", data={"csrf": csrf})
    assert resp.status_code == 200
    assert "permanently delete" in resp.text
    assert "name='confirm' value='yes'" in resp.text
    assert pool.deleted is False


async def test_delete_confirmed_deletes_and_invalidates_cache(
    client, pool, gw2account_client
):
    csrf = await _login_and_get_csrf(client, pool)
    # Seed a cache entry for this person so invalidate_person's effect is observable.
    gw2account_client._cache.set((pool.PERSON_ID, "/tokeninfo", ()), {"x": 1}, 60.0)
    resp = await client.post(
        "/account/delete",
        data={"csrf": csrf, "confirm": "yes"},
        follow_redirects=False,
    )
    assert resp.status_code == 200
    assert "deleted" in resp.text.lower()
    assert pool.deleted is True
    assert gw2account_client._cache.get((pool.PERSON_ID, "/tokeninfo", ())) is None
    assert client.cookies.get(account_routes.SESSION_COOKIE) is None


async def test_delete_confirmed_is_idempotent(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    session_cookie = client.cookies.get(account_routes.SESSION_COOKIE)
    first = await client.post(
        "/account/delete",
        data={"csrf": csrf, "confirm": "yes"},
        follow_redirects=False,
    )
    assert first.status_code == 200
    assert pool.deleted is True
    # The route cleared the session cookie on success; restore it (the signed
    # token itself is still valid/unexpired) to prove a second confirmed POST
    # against an already-deleted person is a harmless no-op, not an error.
    client.cookies.set(account_routes.SESSION_COOKIE, session_cookie)
    second = await client.post(
        "/account/delete",
        data={"csrf": csrf, "confirm": "yes"},
        follow_redirects=False,
    )
    assert second.status_code == 200
    assert "deleted" in second.text.lower()


async def test_delete_post_without_session_400(client, pool):
    resp = await client.post("/account/delete", data={"csrf": "x", "confirm": "yes"})
    assert resp.status_code == 400
    assert pool.deleted is False


async def test_delete_post_missing_csrf_403(client, pool):
    await _login_and_get_csrf(client, pool)
    resp = await client.post("/account/delete", data={"confirm": "yes"})
    assert resp.status_code == 403
    assert pool.deleted is False


async def test_delete_csrf_from_other_session_of_same_user_403(client, pool):
    await _login_and_get_csrf(client, pool)
    foreign = sign_token(
        SIGN_KEY,
        "account-csrf",
        {"jti": "some-other-session"},
        now=time.time(),
        ttl_s=1800.0,
    )
    resp = await client.post(
        "/account/delete", data={"csrf": foreign, "confirm": "yes"}
    )
    assert resp.status_code == 403
    assert pool.deleted is False


async def test_delete_post_bad_origin_403(client, pool):
    csrf = await _login_and_get_csrf(client, pool)
    resp = await client.post(
        "/account/delete",
        data={"csrf": csrf, "confirm": "yes"},
        headers={"origin": "https://evil.example.com"},
    )
    assert resp.status_code == 403
    assert pool.deleted is False


class FakeAccessToken:
    claims = {"sub": "user_01ABC"}


async def test_account_info_without_token(server_deps, account_settings):
    server_deps.settings = account_settings
    mcp = create_server(server_deps)
    async with Client(mcp) as c:
        result = await c.call_tool("account_info", {})
    data = result.data
    assert data["url"] == "https://gw2.example.com/account"
    assert "hosted" in data["note"]
    assert "gw2_key_stored" not in data or data.get("gw2_key_stored") is None


async def test_account_info_with_token(server_deps, account_settings, monkeypatch):
    server_deps.settings = account_settings
    pool = FakePersonsPool()
    server_deps.pool = pool
    monkeypatch.setattr(account_routes, "get_access_token", lambda: FakeAccessToken())
    mcp = create_server(server_deps)
    async with Client(mcp) as c:
        result = await c.call_tool("account_info", {})
    data = result.data
    assert data["url"] == "https://gw2.example.com/account"
    assert data["gw2_key_stored"] is False
    assert data["discord_linked"] is False
    assert data["tier"] == "linked"
    assert "same account you used for /link" in data["note"]


async def test_account_info_db_failure_fails_closed(
    server_deps, account_settings, monkeypatch
):
    class BrokenPool:
        async def fetchrow(self, *a):
            raise ConnectionError("db down")

    server_deps.settings = account_settings
    server_deps.pool = BrokenPool()
    monkeypatch.setattr(account_routes, "get_access_token", lambda: FakeAccessToken())
    mcp = create_server(server_deps)
    async with Client(mcp) as c:
        with pytest.raises(ToolError) as excinfo:
            await c.call_tool("account_info", {})
    message = str(excinfo.value)
    assert "temporarily unavailable" in message
    assert "db down" not in message


@respx.mock
async def test_account_info_reports_permissions(
    server_deps, account_settings, monkeypatch
):
    pool = FakePersonsPool()
    pool.keys["k"] = encrypt_gw2_key(account_settings.gw2_key_encryption_key, "REAL-KEY")
    server_deps.settings = account_settings
    server_deps.pool = pool
    monkeypatch.setattr(account_routes, "get_access_token", lambda: FakeAccessToken())
    mcp = create_server(server_deps)
    respx.get("https://api.guildwars2.com/v2/tokeninfo").respond(
        json={"id": "x", "name": "k", "permissions": ["account", "wallet"]}
    )
    async with Client(mcp) as c:
        result = await c.call_tool("account_info", {})
    data = result.data
    assert data["gw2_key_stored"] is True
    assert data["gw2_key_permissions"] == ["account", "wallet"]
