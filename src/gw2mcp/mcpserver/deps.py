"""Dependency root for the MCP server: pool, HTTP client, cache, clients.

Built lazily on first tool call so the FastMCP server object can be created
synchronously (needed both by the CLI entrypoint and by the agent's in-memory
transport). Tests inject a pre-built ServerDeps with fakes instead.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import asyncpg
import httpx

from gw2mcp.common.db import create_pool
from gw2mcp.common.settings import Settings, get_settings
from gw2mcp.mcpserver.cache import CacheRepo, PostgresCacheRepo
from gw2mcp.mcpserver.gw2account_client import Gw2AccountClient
from gw2mcp.mcpserver.gw2api_client import Gw2ApiClient
from gw2mcp.mcpserver.nameindex import NameIndexRepo
from gw2mcp.mcpserver.poi_index import PoiIndexRepo
from gw2mcp.mcpserver.ratelimit import AsyncRateLimiter
from gw2mcp.mcpserver.wiki_client import WikiClient


@dataclass
class ServerDeps:
    settings: Settings
    pool: asyncpg.Pool | None
    http: httpx.AsyncClient
    cache: CacheRepo
    wiki: WikiClient
    gw2: Gw2ApiClient
    gw2account: Gw2AccountClient

    @classmethod
    async def build(cls, settings: Settings | None = None) -> "ServerDeps":
        settings = settings or get_settings()
        pool = await create_pool(settings.database_url)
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
        return cls(
            settings=settings,
            pool=pool,
            http=http,
            cache=cache,
            wiki=wiki,
            gw2=gw2,
            gw2account=gw2account,
        )

    async def aclose(self) -> None:
        await self.http.aclose()
        if self.pool is not None:
            await self.pool.close()


class DepsHolder:
    """Lazy async singleton for ServerDeps, shared by all registered tools."""

    def __init__(self, deps: ServerDeps | None = None) -> None:
        self._deps = deps
        self._lock = asyncio.Lock()

    async def get(self) -> ServerDeps:
        if self._deps is None:
            async with self._lock:
                if self._deps is None:
                    self._deps = await ServerDeps.build()
        return self._deps
