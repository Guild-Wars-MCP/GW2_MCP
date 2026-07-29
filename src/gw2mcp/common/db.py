"""asyncpg pool factory for the local Supabase Postgres."""

from __future__ import annotations

import asyncio
import json
import logging

import asyncpg

logger = logging.getLogger(__name__)

# APP_ENV=production startup guard (docs/deployment.md): the runtime role must
# be gw2mcp_app, never a role that is superuser, bypasses RLS, or can create
# roles (rolsuper/rolbypassrls/rolcreaterole) — any of those would make the
# per-table RLS policy from the hardening migration moot.
_PRIVILEGE_SQL = (
    "select rolsuper or rolbypassrls or rolcreaterole from pg_roles"
    " where rolname = current_user"
)


async def _init_connection(conn: asyncpg.Connection) -> None:
    # Store/read jsonb as native Python objects instead of strings.
    await conn.set_type_codec(
        "jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
    )


async def create_pool(
    dsn: str, *, min_size: int = 1, max_size: int = 5, forbid_privileged: bool = False
) -> asyncpg.Pool:
    pool = await asyncpg.create_pool(
        dsn, min_size=min_size, max_size=max_size, init=_init_connection
    )
    if forbid_privileged:
        privileged = await pool.fetchval(_PRIVILEGE_SQL)
        if privileged:
            await pool.close()
            raise RuntimeError(
                "APP_ENV=production refuses a superuser/BYPASSRLS database role — "
                "connect as the gw2mcp_app runtime role (docs/deployment.md)."
            )
    return pool


class LazyPool:
    """Lazy-singleton pool that retries creation instead of latching failure.

    Postgres being down must be a transient condition for callers like the
    Discord admission gate (which fails closed while the pool is absent), not
    a process-lifetime outage — so a failed creation is retried on the next
    get() rather than remembered forever. Once created, the pool is memoized;
    asyncpg recovers individual dropped connections on its own.
    """

    def __init__(self, dsn: str, *, max_size: int = 5, forbid_privileged: bool = False) -> None:
        self._dsn = dsn
        self._max_size = max_size
        self._forbid_privileged = forbid_privileged
        self._pool: asyncpg.Pool | None = None
        self._lock = asyncio.Lock()

    async def get(self) -> asyncpg.Pool | None:
        if self._pool is not None:
            return self._pool
        async with self._lock:
            if self._pool is None:
                try:
                    self._pool = await create_pool(
                        self._dsn,
                        max_size=self._max_size,
                        forbid_privileged=self._forbid_privileged,
                    )
                except RuntimeError:
                    # The production privilege guard tripped, not a transient
                    # connectivity failure — retrying (fail-closed: gates deny
                    # while the pool is absent) is still correct, but this is a
                    # misconfiguration, not "Postgres is down," so log loudly
                    # instead of folding it into the generic warning below.
                    logger.error(
                        "database connection rejected by production privilege "
                        "guard; refusing a privileged role (docs/deployment.md)"
                    )
                except Exception:
                    logger.warning("database unreachable; will retry on next use")
        return self._pool

    async def aclose(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
