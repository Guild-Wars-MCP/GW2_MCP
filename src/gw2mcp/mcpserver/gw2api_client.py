"""Official GW2 API client (api.guildwars2.com/v2) — pure HTTP + cache, no MCP."""

from __future__ import annotations

from typing import Any

import httpx

from gw2mcp.common.settings import Settings
from gw2mcp.mcpserver.cache import CacheRepo, cached_call
from gw2mcp.mcpserver.nameindex import NameIndexRepo
from gw2mcp.mcpserver.poi_index import PoiIndexRepo

_DAILY_FRACTALS_CATEGORY = 88  # /v2/achievements/categories id for "Daily Fractals"


class Gw2ApiError(Exception):
    """Honest, model-readable GW2 API failure."""


class Gw2ApiClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        cache: CacheRepo,
        name_index: NameIndexRepo,
        poi_index: PoiIndexRepo,
        settings: Settings,
    ) -> None:
        self._http = http
        self._cache = cache
        self._names = name_index
        self._pois = poi_index
        self._settings = settings

    async def _get(self, path: str, **params: Any) -> Any:
        try:
            resp = await self._http.get(f"{self._settings.gw2_api_url}{path}", params=params)
        except httpx.HTTPError as exc:
            raise Gw2ApiError(f"GW2 API unreachable: {exc}") from exc
        if resp.status_code == 404:
            raise Gw2ApiError(f"GW2 API: not found: {path}")
        if resp.status_code != 200:
            raise Gw2ApiError(f"GW2 API error {resp.status_code} on {path}")
        return resp.json()

    async def get_build_id(self) -> int:
        async def compute() -> int:
            return (await self._get("/build"))["id"]

        return await cached_call(
            self._cache, "gw2_meta", "build_id", self._settings.gw2_build_ttl_s, compute
        )

    async def _get_static(self, path: str, entity_id: int) -> Any:
        # Build number embedded in the key: a new game build changes the key,
        # so stale rows simply age out — no active invalidation machinery.
        build = await self.get_build_id()
        return await cached_call(
            self._cache,
            "gw2_static",
            f"{path}:{entity_id}:b{build}",
            self._settings.gw2_static_ttl_s,
            lambda: self._get(f"{path}/{entity_id}"),
        )

    async def get_item(self, item_id: int) -> dict:
        return await self._get_static("/items", item_id)

    async def get_skill(self, skill_id: int) -> dict:
        return await self._get_static("/skills", skill_id)

    async def get_item_prices(self, item_id: int) -> dict:
        return await cached_call(
            self._cache,
            "gw2_prices",
            str(item_id),
            self._settings.gw2_prices_ttl_s,
            lambda: self._get(f"/commerce/prices/{item_id}"),
        )

    async def search_by_name(self, kind: str, name: str) -> dict:
        """Name->id lookup via the lazy local index (spec §6.3)."""
        status = await self._names.status(kind)
        matches = await self._names.lookup(kind, name)
        if not status["populated"]:
            self._names.ensure_warm(kind)
            return {
                "status": "index_warming",
                "detail": (
                    f"The {kind} name index is still being built"
                    f" ({status['indexed_count']}/{status['total_count'] or '?'} indexed)."
                    f" Partial matches below; if you know the numeric id, use it directly,"
                    f" or try the wiki instead."
                ),
                "matches": matches,
            }
        return {"status": "ok", "matches": matches}

    async def search_waypoints(self, name: str) -> dict:
        """Name->chat-code lookup for waypoints/landmarks via the local POI
        index. Build-scoped: a game-build change marks the index stale and
        triggers a background rebuild (new maps' waypoints appear on their
        own). If the GW2 API is unreachable, the local index still answers."""
        try:
            build: int | None = await self.get_build_id()
        except Gw2ApiError:
            build = None
        status = await self._pois.status(build)
        matches = await self._pois.lookup(name)
        if not status["populated"]:
            self._pois.ensure_warm(build)
            return {
                "status": "index_warming",
                "detail": (
                    "The waypoint/landmark index is being built or refreshed"
                    f" ({status['indexed_count']}/{status['total_count'] or '?'}"
                    " map floors crawled). Partial matches below; retry shortly,"
                    " or fetch the zone's wiki page — its waypoint listings"
                    " include chat codes."
                ),
                "matches": matches,
            }
        return {"status": "ok", "matches": matches}

    async def get_daily_fractals(self) -> dict:
        async def compute() -> dict:
            category = await self._get(
                f"/achievements/categories/{_DAILY_FRACTALS_CATEGORY}"
            )
            ids = category.get("achievements", [])[:25]
            achievements = (
                await self._get("/achievements", ids=",".join(map(str, ids))) if ids else []
            )
            return {
                "category": category.get("name", "Daily Fractals"),
                "achievements": [
                    {"id": a["id"], "name": a["name"], "requirement": a.get("requirement", "")}
                    for a in achievements
                ],
            }

        return await cached_call(
            self._cache, "gw2_meta", "daily_fractals", self._settings.gw2_daily_ttl_s, compute
        )
