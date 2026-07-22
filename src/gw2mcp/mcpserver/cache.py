"""TTL cache repository backed by the cache_entries table.

An explicit repository object (not a decorator): cache keys differ per call
site, and the fake used in unit tests is trivial to swap in.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Protocol

import asyncpg


class CacheRepo(Protocol):
    async def get(self, namespace: str, key: str) -> Any | None: ...

    async def set(self, namespace: str, key: str, value: Any, ttl_s: int) -> None: ...


async def cached_call(
    cache: CacheRepo,
    namespace: str,
    key: str,
    ttl_s: int,
    compute: Callable[[], Awaitable[Any]],
) -> Any:
    """Cache-aside in one place: get, or compute + set. Errors in compute
    propagate uncached."""
    value = await cache.get(namespace, key)
    if value is None:
        value = await compute()
        await cache.set(namespace, key, value, ttl_s)
    return value


class PostgresCacheRepo:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def get(self, namespace: str, key: str) -> Any | None:
        row = await self._pool.fetchrow(
            "select value from cache_entries"
            " where namespace = $1 and key = $2 and expires_at > now()",
            namespace,
            key,
        )
        return row["value"] if row else None

    async def set(self, namespace: str, key: str, value: Any, ttl_s: int) -> None:
        await self._pool.execute(
            "insert into cache_entries (namespace, key, value, expires_at)"
            " values ($1, $2, $3, now() + make_interval(secs => $4))"
            " on conflict (namespace, key) do update"
            "   set value = excluded.value, expires_at = excluded.expires_at,"
            "       created_at = now()",
            namespace,
            key,
            value,
            float(ttl_s),
        )
