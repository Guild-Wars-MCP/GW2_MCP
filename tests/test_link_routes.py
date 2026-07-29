"""/link web flow: browser binding, confirmation page, write only on confirm."""

from __future__ import annotations

import time

import httpx
import pytest
import respx
from httpx import ASGITransport

from gw2mcp.auth.linktoken import sign_token
from gw2mcp.mcpserver.app import create_server

AUTH_JSON = {"user": {"id": "user_01ABC", "email": "p@example.com"}}
SIGN_KEY = "sign-key"


@pytest.fixture
def linked_settings(settings):
    settings.workos_client_id = "client_123"
    settings.workos_api_key = "sk_test"
    settings.public_base_url = "https://gw2.example.com"
    settings.link_signing_key = SIGN_KEY

    from cryptography.fernet import Fernet

    settings.gw2_key_encryption_key = Fernet.generate_key().decode()
    return settings


@pytest.fixture
async def client(server_deps, linked_settings):
    server_deps.settings = linked_settings
    mcp = create_server(server_deps)
    transport = ASGITransport(app=mcp.http_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="https://gw2.example.com"
    ) as c:
        yield c


def _bot_state():
    return sign_token(
        SIGN_KEY,
        "link",
        {"discord_id": "555", "name": "tester"},
        now=time.time(),
        ttl_s=600.0,
    )


async def _start(client):
    """Run /link/start; the client jar now holds the nonce cookie. Returns the
    augmented state parsed out of the AuthKit redirect URL."""
    resp = await client.get(f"/link/start?state={_bot_state()}", follow_redirects=False)
    assert resp.status_code in (302, 303, 307)
    location = resp.headers["location"]
    assert location.startswith("https://api.workos.com/user_management/authorize?")
    from urllib.parse import parse_qs, urlparse

    return parse_qs(urlparse(location).query)["state"][0]


async def test_start_sets_nonce_cookie_and_redirects(client):
    await _start(client)
    assert client.cookies.get("gw2mcp_link_nonce")


async def test_start_bad_state_400(client):
    resp = await client.get("/link/start?state=garbage")
    assert resp.status_code == 400
    assert resp.headers["cache-control"] == "no-store"


async def test_start_rejects_augmented_state(client):
    """The augmented state /link/start mints (with "nh") must not be
    re-accepted by /link/start — otherwise link states are infinitely
    renewable by feeding the output back as input."""
    augmented = await _start(client)
    resp = await client.get(f"/link/start?state={augmented}")
    assert resp.status_code == 400


async def test_callback_rejects_bot_state_without_nh(client):
    """Skipping /link/start (no nonce binding) must fail."""
    resp = await client.get(f"/link/callback?state={_bot_state()}&code=CODE")
    assert resp.status_code == 400


@respx.mock
async def test_callback_renders_confirm_and_writes_nothing(client, monkeypatch):
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(200, json=AUTH_JSON)
    )
    from gw2mcp.mcpserver import link_routes

    called = []

    async def fake_link(pool, discord_id, workos_id):
        called.append((discord_id, workos_id))

    monkeypatch.setattr(link_routes.persons, "link_discord", fake_link)
    state = await _start(client)
    resp = await client.get(f"/link/callback?state={state}&code=CODE")
    assert resp.status_code == 200
    assert "tester" in resp.text
    assert "p@example.com" in resp.text
    assert "/link/confirm" in resp.text
    assert called == []  # callback must not write


async def test_callback_oversized_code_400_no_exchange_call(client, monkeypatch):
    """Credible-challenge C7: an over-length `code` must be rejected by the
    length bound alone, before the WorkOS code-exchange HTTP call."""
    from gw2mcp.mcpserver import link_routes

    called = []

    async def fake_exchange(http, s, code):
        called.append(code)
        raise AssertionError("exchange_code must not be called for an oversized code")

    monkeypatch.setattr(link_routes, "exchange_code", fake_exchange)
    state = await _start(client)
    oversized_code = "x" * 3000
    resp = await client.get(f"/link/callback?state={state}&code={oversized_code}")
    assert resp.status_code == 400
    assert called == []


@respx.mock
async def test_callback_without_nonce_cookie_400(client):
    """Login-CSRF: a valid state/code redeemed in a browser that didn't start
    the flow must fail."""
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(200, json=AUTH_JSON)
    )
    state = await _start(client)
    client.cookies.clear()  # "victim's browser"
    resp = await client.get(f"/link/callback?state={state}&code=CODE")
    assert resp.status_code == 400


@respx.mock
async def _confirm_token(client):
    """Drive start+callback, return the confirm token from the rendered form."""
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(200, json=AUTH_JSON)
    )
    state = await _start(client)
    resp = await client.get(f"/link/callback?state={state}&code=CODE")
    import re

    match = re.search(r"name='token' value='([^']+)'", resp.text)
    assert match, resp.text
    return match.group(1)


async def test_confirm_happy_path_links(client, monkeypatch):
    from gw2mcp.auth.persons import LinkOutcome
    from gw2mcp.mcpserver import link_routes

    called = []

    async def fake_link(pool, discord_id, workos_id):
        called.append((discord_id, workos_id))
        return LinkOutcome.LINKED

    monkeypatch.setattr(link_routes.persons, "link_discord", fake_link)
    token = await _confirm_token(client)
    resp = await client.post("/link/confirm", data={"token": token})
    assert resp.status_code == 200
    assert "Linked" in resp.text
    assert called == [("555", "user_01ABC")]


async def test_confirm_bad_origin_403(client, monkeypatch):
    from gw2mcp.mcpserver import link_routes

    called = []

    async def fake_link(pool, discord_id, workos_id):
        called.append(1)

    monkeypatch.setattr(link_routes.persons, "link_discord", fake_link)
    token = await _confirm_token(client)
    resp = await client.post(
        "/link/confirm",
        data={"token": token},
        headers={"origin": "https://evil.example.com"},
    )
    assert resp.status_code == 403
    assert called == []


async def test_confirm_without_nonce_cookie_400(client, monkeypatch):
    from gw2mcp.mcpserver import link_routes

    called = []

    async def fake_link(pool, discord_id, workos_id):
        called.append(1)

    monkeypatch.setattr(link_routes.persons, "link_discord", fake_link)
    token = await _confirm_token(client)
    client.cookies.clear()
    resp = await client.post("/link/confirm", data={"token": token})
    assert resp.status_code == 400
    assert called == []


async def test_confirm_replay_after_success_fails(client, monkeypatch):
    """The happy path deletes the nonce cookie; replaying the confirm token
    afterwards must fail."""
    from gw2mcp.auth.persons import LinkOutcome
    from gw2mcp.mcpserver import link_routes

    async def fake_link(pool, discord_id, workos_id):
        return LinkOutcome.LINKED

    monkeypatch.setattr(link_routes.persons, "link_discord", fake_link)
    token = await _confirm_token(client)
    first = await client.post("/link/confirm", data={"token": token})
    assert first.status_code == 200
    second = await client.post("/link/confirm", data={"token": token})
    assert second.status_code == 400


@respx.mock
async def test_callback_exchange_failure_502(client):
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(400, json={})
    )
    state = await _start(client)
    resp = await client.get(f"/link/callback?state={state}&code=BAD")
    assert resp.status_code == 502


async def test_callback_expired_state_400(client):
    token = sign_token(
        SIGN_KEY,
        "link",
        {"discord_id": "555", "name": "t", "nh": "x"},
        now=0.0,
        ttl_s=1.0,
    )
    resp = await client.get(f"/link/callback?state={token}&code=CODE")
    assert resp.status_code == 400
