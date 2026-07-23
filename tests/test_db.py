"""LazyPool: lazy creation, retry-not-latch on failure, memoize on success."""

from __future__ import annotations

import gw2mcp.common.db as db
from gw2mcp.common.db import LazyPool

# Port 1 -> connection refused fast, same convention as conftest's settings.
UNREACHABLE_DSN = "postgresql://postgres:postgres@127.0.0.1:1/postgres"


class FakePgPool:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


async def test_get_returns_none_when_unreachable():
    pool = LazyPool(UNREACHABLE_DSN)
    assert await pool.get() is None


async def test_failure_retries_then_success_memoizes(monkeypatch):
    calls = 0
    fake = FakePgPool()

    async def fake_create_pool(dsn, *, min_size=1, max_size=5):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("db down")
        return fake

    monkeypatch.setattr(db, "create_pool", fake_create_pool)
    pool = LazyPool("postgresql://ignored")

    assert await pool.get() is None  # first attempt fails, no latch
    assert await pool.get() is fake  # second attempt retries and succeeds
    assert await pool.get() is fake  # memoized
    assert calls == 2


async def test_aclose_without_connection_is_noop_and_closes_after(monkeypatch):
    fake = FakePgPool()

    async def fake_create_pool(dsn, *, min_size=1, max_size=5):
        return fake

    pool = LazyPool("postgresql://ignored")
    await pool.aclose()  # never connected: no-op

    monkeypatch.setattr(db, "create_pool", fake_create_pool)
    await pool.get()
    await pool.aclose()
    assert fake.closed
