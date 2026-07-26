"""Link flow web routes: state validation, redirect, callback outcomes."""

from __future__ import annotations

import httpx
import pytest
import respx
from httpx import ASGITransport

from gw2mcp.mcpserver.app import create_server

AUTH_JSON = {"user": {"id": "user_01ABC", "email": "p@example.com"}}


@pytest.fixture
def linked_settings(settings):
    settings.workos_client_id = "client_123"
    settings.workos_api_key = "sk_test"
    settings.public_base_url = "https://gw2.example.com"
    settings.link_signing_key = "sign-key"
    return settings


@pytest.fixture
async def client(server_deps, linked_settings):
    server_deps.settings = linked_settings
    mcp = create_server(server_deps)
    transport = ASGITransport(app=mcp.http_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _state(key="sign-key"):
    import time

    from gw2mcp.auth.linktoken import sign_token

    return sign_token(key, "link", {"discord_id": "555", "name": "tester"}, now=time.time(), ttl_s=600.0)


async def test_start_redirects_to_workos(client):
    resp = await client.get(f"/link/start?state={_state()}", follow_redirects=False)
    assert resp.status_code in (302, 307)
    assert resp.headers["location"].startswith(
        "https://api.workos.com/user_management/authorize?"
    )


async def test_start_bad_state_400(client):
    resp = await client.get("/link/start?state=garbage")
    assert resp.status_code == 400


@respx.mock
async def test_callback_success(client, monkeypatch):
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(200, json=AUTH_JSON)
    )
    from gw2mcp.auth.persons import LinkOutcome
    from gw2mcp.mcpserver import link_routes

    async def fake_link(pool, discord_id, workos_id):
        assert discord_id == "555"
        assert workos_id == "user_01ABC"
        return LinkOutcome.LINKED

    monkeypatch.setattr(link_routes.persons, "link_discord", fake_link)
    resp = await client.get(f"/link/callback?state={_state()}&code=CODE")
    assert resp.status_code == 200
    assert "Linked" in resp.text


@respx.mock
async def test_callback_exchange_failure_502(client):
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(400, json={})
    )
    resp = await client.get(f"/link/callback?state={_state()}&code=BAD")
    assert resp.status_code == 502


async def test_callback_expired_state_400(client):
    from gw2mcp.auth.linktoken import sign_token

    token = sign_token("sign-key", "link", {"discord_id": "555", "name": "tester"}, now=0.0, ttl_s=1.0)  # long expired
    resp = await client.get(f"/link/callback?state={token}&code=CODE")
    assert resp.status_code == 400
