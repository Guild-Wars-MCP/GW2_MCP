"""Dependency root for the MCP server: pool, HTTP client, cache, clients.

Built lazily on first tool call so the FastMCP server object can be created
synchronously (needed both by the CLI entrypoint and by the agent's in-memory
transport). Tests inject a pre-built ServerDeps with fakes instead.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field

import asyncpg
import httpx

from gw2mcp.common import retention
from gw2mcp.common.db import create_pool
from gw2mcp.common.settings import Settings, get_settings
from gw2mcp.mcpserver.cache import CacheRepo, PostgresCacheRepo
from gw2mcp.mcpserver.gw2account_client import Gw2AccountClient
from gw2mcp.mcpserver.gw2api_client import Gw2ApiClient
from gw2mcp.mcpserver.nameindex import NameIndexRepo
from gw2mcp.mcpserver.poi_index import PoiIndexRepo
from gw2mcp.mcpserver.ratelimit import AsyncRateLimiter
from gw2mcp.mcpserver.wiki_client import WikiClient


class _PoolHandle:
    """Adapts a plain, already-created asyncpg pool to the `lazy_pool`
    duck type `retention.sweep_forever` expects (an object with async
    `get()`) — unlike the Discord bot's LazyPool, ServerDeps builds its pool
    once up front, so there's nothing to lazily create here."""

    def __init__(self, pool: asyncpg.Pool | None) -> None:
        self._pool = pool

    async def get(self) -> asyncpg.Pool | None:
        return self._pool


def _start_sweeper_task(
    pool: asyncpg.Pool | None, settings: Settings, *, start_sweeper: bool
) -> asyncio.Task | None:
    """Gates Task 7's retention sweeper behind `start_sweeper` so the
    in-process embedding (the Discord bot's own MCP server, built via
    build_client_factory) doesn't end up running a second sweep_forever
    loop alongside the bot's own — see _PoolHandle's docstring for why this
    one needs its own pool handle at all. Split out from build() so the
    gating logic can be unit-tested without a real Postgres connection."""
    if not start_sweeper:
        return None
    return asyncio.create_task(retention.sweep_forever(_PoolHandle(pool), settings))


@dataclass
class ServerDeps:
    settings: Settings
    pool: asyncpg.Pool | None
    http: httpx.AsyncClient
    cache: CacheRepo
    wiki: WikiClient
    gw2: Gw2ApiClient
    gw2account: Gw2AccountClient
    # Task 7 retention sweeper task handle, set by build() right after
    # construction. No run_log_path here — the MCP server has no run.jsonl of
    # its own (that's the Discord/agent-core adapter's artifact); this sweep
    # only owns the four DB tables.
    _sweep_task: asyncio.Task | None = field(default=None, repr=False)

    @classmethod
    async def build(
        cls, settings: Settings | None = None, *, start_sweeper: bool = True
    ) -> "ServerDeps":
        settings = settings or get_settings()
        pool = await create_pool(
            settings.database_url, forbid_privileged=settings.app_env == "production"
        )
        http = httpx.AsyncClient(
            headers={"User-Agent": settings.wiki_user_agent},
            timeout=httpx.Timeout(30.0),
            follow_redirects=True,
        )
        cache = PostgresCacheRepo(pool)
        limiter = AsyncRateLimiter(settings.wiki_rate_per_sec)
        wiki = WikiClient(http, cache, limiter, settings)
        names = NameIndexRepo(pool, http, settings)
        pois = PoiIndexRepo(pool, http, settings)
        gw2 = Gw2ApiClient(http, cache, names, pois, settings)
        gw2account = Gw2AccountClient(http, settings)
        deps = cls(
            settings=settings,
            pool=pool,
            http=http,
            cache=cache,
            wiki=wiki,
            gw2=gw2,
            gw2account=gw2account,
        )
        # Task 7: the only place run_traces/mcp_tool_calls/cache_entries/
        # budget_ledger pruning happens — never inline on a request path.
        # Cancelled in aclose() below; nothing in this process currently
        # calls aclose() on shutdown (no lifespan hook is wired for the
        # stdio/HTTP FastMCP entrypoints), so today process exit is what
        # actually reaps this task — aclose() is here for whenever that gap
        # is closed, and so tests/embedders that DO call it behave correctly.
        # start_sweeper=False is how the embedding Discord bot (whose own
        # setup_hook already runs the process-wide sweeper) avoids a second,
        # duplicate sweep_forever loop over its in-process MCP server's
        # ServerDeps — see mcp_client.build_client_factory.
        deps._sweep_task = _start_sweeper_task(pool, settings, start_sweeper=start_sweeper)
        return deps

    async def aclose(self) -> None:
        if self._sweep_task is not None:
            self._sweep_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweep_task
        await self.http.aclose()
        if self.pool is not None:
            await self.pool.close()


class DepsHolder:
    """Lazy async singleton for ServerDeps, shared by all registered tools.

    `start_sweeper` only matters on the lazy-build path (`deps=None`): a
    pre-built ServerDeps (tests, or a caller that built its own) already
    made that call when it was constructed."""

    def __init__(self, deps: ServerDeps | None = None, *, start_sweeper: bool = True) -> None:
        self._deps = deps
        self._start_sweeper = start_sweeper
        self._lock = asyncio.Lock()

    async def get(self) -> ServerDeps:
        if self._deps is None:
            async with self._lock:
                if self._deps is None:
                    self._deps = await ServerDeps.build(start_sweeper=self._start_sweeper)
        return self._deps
