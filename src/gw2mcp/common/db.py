"""asyncpg pool factory for the local Supabase Postgres."""

from __future__ import annotations

import asyncio
import json
import logging

import asyncpg

logger = logging.getLogger(__name__)


async def _init_connection(conn: asyncpg.Connection) -> None:
    # Store/read jsonb as native Python objects instead of strings.
    await conn.set_type_codec(
        "jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
    )


async def create_pool(dsn: str, *, min_size: int = 1, max_size: int = 5) -> asyncpg.Pool:
    return await asyncpg.create_pool(
        dsn, min_size=min_size, max_size=max_size, init=_init_connection
    )


class LazyPool:
    """Lazy-singleton pool that retries creation instead of latching failure.

    Postgres being down must be a transient condition for callers like the
    Discord admission gate (which fails closed while the pool is absent), not
    a process-lifetime outage — so a failed creation is retried on the next
    get() rather than remembered forever. Once created, the pool is memoized;
    asyncpg recovers individual dropped connections on its own.
    """

    def __init__(self, dsn: str, *, max_size: int = 5) -> None:
        self._dsn = dsn
        self._max_size = max_size
        self._pool: asyncpg.Pool | None = None
        self._lock = asyncio.Lock()

    async def get(self) -> asyncpg.Pool | None:
        if self._pool is not None:
            return self._pool
        async with self._lock:
            if self._pool is None:
                try:
                    self._pool = await create_pool(self._dsn, max_size=self._max_size)
                except Exception:
                    logger.warning("database unreachable; will retry on next use")
        return self._pool

    async def aclose(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
