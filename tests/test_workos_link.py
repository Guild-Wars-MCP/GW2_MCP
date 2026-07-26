"""WorkOS link-flow HTTP contract: authorize URL shape, code exchange, errors."""

from __future__ import annotations

import httpx
import pytest
import respx

from gw2mcp.auth.workos_link import ExchangeError, WorkOSUser, authorize_url, exchange_code

AUTH_JSON = {"user": {"id": "user_01ABC", "email": "p@example.com"}, "access_token": "tok"}


def _settings(settings):
    settings.workos_client_id = "client_123"
    settings.workos_api_key = "sk_test_456"
    settings.public_base_url = "https://gw2.example.com"
    return settings


def test_authorize_url_contains_required_params(settings):
    url = authorize_url(_settings(settings), "STATE_TOKEN")
    assert url.startswith("https://api.workos.com/user_management/authorize?")
    assert "client_id=client_123" in url
    assert "response_type=code" in url
    assert "provider=authkit" in url
    assert "state=STATE_TOKEN" in url
    assert "redirect_uri=https%3A%2F%2Fgw2.example.com%2Flink%2Fcallback" in url


def test_authorize_url_custom_redirect_path(settings):
    url = authorize_url(_settings(settings), "STATE", path="/account/callback")
    assert "redirect_uri=https%3A%2F%2Fgw2.example.com%2Faccount%2Fcallback" in url


@respx.mock
async def test_exchange_code_success(settings):
    route = respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(200, json=AUTH_JSON)
    )
    async with httpx.AsyncClient() as http:
        user = await exchange_code(http, _settings(settings), "CODE123")
    assert user == WorkOSUser(id="user_01ABC", email="p@example.com")
    body = route.calls[0].request.content
    assert b'"grant_type": "authorization_code"' in body or b'"grant_type":"authorization_code"' in body


@respx.mock
async def test_exchange_non_200_raises(settings):
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(400, json={"error": "invalid_grant"})
    )
    async with httpx.AsyncClient() as http:
        with pytest.raises(ExchangeError):
            await exchange_code(http, _settings(settings), "BAD")


@respx.mock
async def test_exchange_malformed_body_raises(settings):
    respx.post("https://api.workos.com/user_management/authenticate").mock(
        return_value=httpx.Response(200, json={"unexpected": True})
    )
    async with httpx.AsyncClient() as http:
        with pytest.raises(ExchangeError):
            await exchange_code(http, _settings(settings), "CODE")
