"""Authenticated GW2 account client: in-memory cache, error taxonomy, tokeninfo."""

from __future__ import annotations

import httpx
import pytest
import respx

from gw2mcp.mcpserver.gw2account_client import (
    Gw2AccountAuthError,
    Gw2AccountClient,
    Gw2AccountError,
    Gw2AccountNotFound,
    Gw2AccountPermissionError,
    Gw2AccountRateLimited,
    MemoryTtlCache,
)

API = "https://api.guildwars2.com/v2"


def test_memory_ttl_cache_roundtrip_and_expiry():
    clock = {"t": 100.0}
    cache = MemoryTtlCache(now=lambda: clock["t"])
    cache.set(("p1", "/account/bank", ()), [1, 2], ttl_s=60)
    assert cache.get(("p1", "/account/bank", ())) == [1, 2]
    clock["t"] = 161.0
    assert cache.get(("p1", "/account/bank", ())) is None


def test_memory_ttl_cache_person_isolation_and_invalidation():
    cache = MemoryTtlCache()
    cache.set(("p1", "/account/bank", ()), "a", ttl_s=60)
    cache.set(("p2", "/account/bank", ()), "b", ttl_s=60)
    assert cache.get(("p2", "/account/bank", ())) == "b"
    cache.invalidate_person("p1")
    assert cache.get(("p1", "/account/bank", ())) is None
    assert cache.get(("p2", "/account/bank", ())) == "b"


def test_memory_ttl_cache_delete():
    cache = MemoryTtlCache()
    cache.set(("p1", "/tokeninfo", ()), {"permissions": []}, ttl_s=300)
    cache.delete(("p1", "/tokeninfo", ()))
    assert cache.get(("p1", "/tokeninfo", ())) is None


@pytest.fixture
def account_client(http_client, settings) -> Gw2AccountClient:
    return Gw2AccountClient(http_client, settings)


@respx.mock
async def test_get_sends_bearer_and_caches(account_client):
    route = respx.get(f"{API}/account/wallet").respond(json=[{"id": 1, "value": 5}])
    data = await account_client.get("p1", "SECRET-KEY", "/account/wallet")
    assert data == [{"id": 1, "value": 5}]
    assert route.calls[0].request.headers["Authorization"] == "Bearer SECRET-KEY"
    await account_client.get("p1", "SECRET-KEY", "/account/wallet")
    assert route.call_count == 1  # second call cached


@respx.mock
async def test_cache_is_per_person(account_client):
    route = respx.get(f"{API}/account/wallet").respond(json=[])
    await account_client.get("p1", "K1", "/account/wallet")
    await account_client.get("p2", "K2", "/account/wallet")
    assert route.call_count == 2


@respx.mock
async def test_error_taxonomy(account_client):
    respx.get(f"{API}/account/bank").respond(status_code=401)
    with pytest.raises(Gw2AccountAuthError):
        await account_client.get("p1", "BAD", "/account/bank")

    respx.get(f"{API}/account/materials").respond(
        status_code=403, json={"text": "requires scope inventories"}
    )
    with pytest.raises(Gw2AccountPermissionError) as perm:
        await account_client.get("p1", "K", "/account/materials")
    assert perm.value.text == "requires scope inventories"

    respx.get(f"{API}/characters/Nope").respond(status_code=404)
    with pytest.raises(Gw2AccountNotFound):
        await account_client.get("p1", "K", "/characters/Nope")

    respx.get(f"{API}/account/dyes").respond(
        status_code=429, headers={"Retry-After": "30"}
    )
    with pytest.raises(Gw2AccountRateLimited) as rl:
        await account_client.get("p1", "K", "/account/dyes")
    assert rl.value.retry_after_s == 30.0

    respx.get(f"{API}/account").respond(status_code=503)
    with pytest.raises(Gw2AccountError):
        await account_client.get("p1", "K", "/account")


@respx.mock
async def test_errors_are_not_cached(account_client):
    route = respx.get(f"{API}/account").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json={"name": "A.1234"})]
    )
    with pytest.raises(Gw2AccountError):
        await account_client.get("p1", "K", "/account")
    assert (await account_client.get("p1", "K", "/account"))["name"] == "A.1234"
    assert route.call_count == 2


@respx.mock
async def test_tokeninfo_cached_and_invalidatable(account_client):
    route = respx.get(f"{API}/tokeninfo").respond(
        json={"id": "x", "name": "gw2mcp", "permissions": ["account", "wallet"]}
    )
    info = await account_client.tokeninfo("p1", "K")
    assert info["permissions"] == ["account", "wallet"]
    await account_client.tokeninfo("p1", "K")
    assert route.call_count == 1
    account_client.invalidate_tokeninfo("p1")
    await account_client.tokeninfo("p1", "K")
    assert route.call_count == 2
