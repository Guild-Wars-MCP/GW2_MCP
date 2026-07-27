"""Authenticated GW2 account client: in-memory cache, error taxonomy, tokeninfo."""

from __future__ import annotations

from gw2mcp.mcpserver.gw2account_client import MemoryTtlCache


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
