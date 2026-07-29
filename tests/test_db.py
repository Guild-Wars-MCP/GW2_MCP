"""LazyPool: lazy creation, retry-not-latch on failure, memoize on success.

Also covers the APP_ENV=production privilege guard (docs/deployment.md):
create_pool(forbid_privileged=True) refuses a superuser/BYPASSRLS/CREATEROLE
role, and LazyPool surfaces that as a loud ERROR log rather than folding it
into the generic "database unreachable" retry warning. All privilege-guard
tests use fakes only — the guard is never run against a live database here
(the local DB user is postgres, which may trip rolcreaterole/rolbypassrls on
Supabase; see tests/test_db_privileges_integration.py for the live-DB check).
"""

from __future__ import annotations

import logging

import pytest

import gw2mcp.common.db as db
from gw2mcp.common.db import LazyPool

# Port 1 -> connection refused fast, same convention as conftest's settings.
UNREACHABLE_DSN = "postgresql://postgres:postgres@127.0.0.1:1/postgres"


class FakePgPool:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakePrivilegedPool:
    """Fake asyncpg pool for exercising the forbid_privileged branch of
    create_pool without touching a real database."""

    def __init__(self, privileged: bool) -> None:
        self._privileged = privileged
        self.closed = False
        self.fetchval_calls: list[str] = []

    async def fetchval(self, query, *args):
        self.fetchval_calls.append(query)
        return self._privileged

    async def close(self) -> None:
        self.closed = True


async def test_get_returns_none_when_unreachable():
    pool = LazyPool(UNREACHABLE_DSN)
    assert await pool.get() is None


async def test_failure_retries_then_success_memoizes(monkeypatch):
    calls = 0
    fake = FakePgPool()

    async def fake_create_pool(dsn, *, min_size=1, max_size=5, forbid_privileged=False):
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

    async def fake_create_pool(dsn, *, min_size=1, max_size=5, forbid_privileged=False):
        return fake

    pool = LazyPool("postgresql://ignored")
    await pool.aclose()  # never connected: no-op

    monkeypatch.setattr(db, "create_pool", fake_create_pool)
    await pool.get()
    await pool.aclose()
    assert fake.closed


async def test_create_pool_forbid_privileged_rejects_privileged_role(monkeypatch):
    fake = FakePrivilegedPool(privileged=True)

    async def fake_asyncpg_create_pool(dsn, *, min_size=1, max_size=5, init=None):
        return fake

    monkeypatch.setattr(db.asyncpg, "create_pool", fake_asyncpg_create_pool)

    with pytest.raises(RuntimeError, match="gw2mcp_app"):
        await db.create_pool("postgresql://ignored", forbid_privileged=True)

    assert fake.fetchval_calls  # the privilege query was actually issued
    assert fake.closed  # pool must be closed before raising, not leaked


async def test_create_pool_forbid_privileged_false_skips_privilege_query(monkeypatch):
    # privileged=True on the fake would fail the test if the query ran at all.
    fake = FakePrivilegedPool(privileged=True)

    async def fake_asyncpg_create_pool(dsn, *, min_size=1, max_size=5, init=None):
        return fake

    monkeypatch.setattr(db.asyncpg, "create_pool", fake_asyncpg_create_pool)

    pool = await db.create_pool("postgresql://ignored", forbid_privileged=False)

    assert pool is fake
    assert fake.fetchval_calls == []
    assert not fake.closed


async def test_create_pool_forbid_privileged_allows_nonprivileged_role(monkeypatch):
    fake = FakePrivilegedPool(privileged=False)

    async def fake_asyncpg_create_pool(dsn, *, min_size=1, max_size=5, init=None):
        return fake

    monkeypatch.setattr(db.asyncpg, "create_pool", fake_asyncpg_create_pool)

    pool = await db.create_pool("postgresql://ignored", forbid_privileged=True)

    assert pool is fake
    assert fake.fetchval_calls  # the query ran and found the role clean
    assert not fake.closed


async def test_lazypool_get_logs_error_and_returns_none_when_guard_trips(monkeypatch, caplog):
    async def fake_create_pool(dsn, *, max_size=5, forbid_privileged=False):
        raise RuntimeError(
            "APP_ENV=production refuses a superuser/BYPASSRLS database role — "
            "connect as the gw2mcp_app runtime role (docs/deployment.md)."
        )

    monkeypatch.setattr(db, "create_pool", fake_create_pool)
    pool = LazyPool("postgresql://ignored", forbid_privileged=True)

    with caplog.at_level(logging.ERROR, logger="gw2mcp.common.db"):
        result = await pool.get()

    assert result is None
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    assert not any(r.levelno == logging.WARNING for r in caplog.records)


async def test_lazypool_get_logs_warning_for_ordinary_connection_error(monkeypatch, caplog):
    async def fake_create_pool(dsn, *, max_size=5, forbid_privileged=False):
        raise ConnectionError("db down")

    monkeypatch.setattr(db, "create_pool", fake_create_pool)
    pool = LazyPool("postgresql://ignored")

    with caplog.at_level(logging.WARNING, logger="gw2mcp.common.db"):
        result = await pool.get()

    assert result is None
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert not any(r.levelno == logging.ERROR for r in caplog.records)
