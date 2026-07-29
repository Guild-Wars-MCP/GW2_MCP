"""Lazy name->chat-code index for GW2 map POIs (waypoints, landmarks).

Same lazy-warm shape as nameindex.py, but a separate repo: the fetch is a
continent-floor tree crawl (~180 large responses), not a flat id-list chunk
fetch, and rows carry chat_link/map/continent context items and skills never
need. Unlike name_index, this index is cheap enough to rebuild in full, so a
game-build change (recorded in name_index_meta.build_id, kind='poi') marks it
stale and the next lookup triggers an atomic rebuild — new maps' waypoints
appear without manual resets.
"""

from __future__ import annotations

import asyncio
import logging

import asyncpg
import httpx

from gw2mcp.common.settings import Settings
from gw2mcp.mcpserver.nameindex import escape_like
from gw2mcp.mcpserver.poi_floors import PoiRow, dedupe_rows, flatten_floor

logger = logging.getLogger(__name__)

_KIND = "poi"
_CONTINENT_IDS = (1, 2)  # Tyria, the Mists
_CONCURRENCY = 5
_PROGRESS_BATCH = 25  # floors per indexed_count progress write


class PoiIndexRepo:
    def __init__(self, pool: asyncpg.Pool, http: httpx.AsyncClient, settings: Settings) -> None:
        self._pool = pool
        self._http = http
        self._settings = settings
        self._warm_task: asyncio.Task | None = None

    async def status(self, current_build: int | None) -> dict:
        """Warm-state bookkeeping. A build mismatch reports populated=False —
        staleness folds into the existing 'not populated yet' contract. With
        current_build=None (GW2 API unreachable) any populated row counts, so
        the local index keeps answering while the API is down."""
        row = await self._pool.fetchrow(
            "select populated, indexed_count, total_count, build_id"
            " from name_index_meta where kind = $1",
            _KIND,
        )
        if row is None:
            return {"populated": False, "indexed_count": 0, "total_count": None}
        populated = row["populated"] and (
            current_build is None or row["build_id"] == current_build
        )
        return {
            "populated": populated,
            "indexed_count": row["indexed_count"],
            "total_count": row["total_count"],
        }

    async def lookup(self, name: str, limit: int = 10) -> list[dict]:
        needle = name.strip().lower()
        pattern = escape_like(needle)
        rows = await self._pool.fetch(
            "select name, poi_type, chat_link, map_name, continent_name from poi_index"
            " where name_lower = $1"
            " union all"
            " (select name, poi_type, chat_link, map_name, continent_name from poi_index"
            "  where name_lower like '%' || $2 || '%' escape '\\' and name_lower <> $1"
            "  order by length(name_lower) limit $3)"
            " limit $3",
            needle,
            pattern,
            limit,
        )
        return [
            {
                "name": r["name"],
                "type": r["poi_type"],
                "chat_link": r["chat_link"],
                "map": r["map_name"],
                "continent": r["continent_name"],
            }
            for r in rows
        ]

    def ensure_warm(self, target_build: int | None) -> None:
        """Kick off a background (re)build if one isn't already running.
        A build change arriving mid-warm is picked up by the next lookup's
        status check, not by cancelling the running task."""
        if self._warm_task and not self._warm_task.done():
            return
        self._warm_task = asyncio.create_task(self._warm(target_build))

    async def _warm(self, target_build: int | None) -> None:
        if (await self.status(target_build))["populated"]:
            return
        try:
            resp = await self._http.get(
                f"{self._settings.gw2_api_url}/continents",
                params={"ids": ",".join(map(str, _CONTINENT_IDS))},
            )
            resp.raise_for_status()
            floors = [
                (c["id"], c["name"], floor_id)
                for c in resp.json()
                for floor_id in c["floors"]
            ]
            await self._pool.execute(
                "insert into name_index_meta (kind, populated, total_count)"
                " values ($1, false, $2)"
                " on conflict (kind) do update set total_count = $2, updated_at = now()",
                _KIND,
                len(floors),
            )

            sem = asyncio.Semaphore(_CONCURRENCY)
            failed = 0

            async def fetch_floor(cont_id: int, cont_name: str, floor_id: int) -> list[PoiRow]:
                nonlocal failed
                async with sem:
                    r = await self._http.get(
                        f"{self._settings.gw2_api_url}/continents/{cont_id}/floors/{floor_id}"
                    )
                if r.status_code != 200:
                    failed += 1
                    return []
                return flatten_floor(r.json(), cont_name)

            all_rows: list[PoiRow] = []
            for batch_start in range(0, len(floors), _PROGRESS_BATCH):
                batch = floors[batch_start : batch_start + _PROGRESS_BATCH]
                results = await asyncio.gather(*(fetch_floor(*f) for f in batch))
                all_rows.extend(row for chunk in results for row in chunk)
                await self._pool.execute(
                    "update name_index_meta set indexed_count = $2, updated_at = now()"
                    " where kind = $1",
                    _KIND,
                    batch_start + len(batch),
                )

            if failed:
                # All-or-nothing: a partial index marked populated would hide
                # the missing waypoints until the next build change. Leave the
                # previous table intact; the next lookup retries the warm.
                logger.warning(
                    "poi index warm incomplete, keeping previous index",
                    extra={"data": {"failed_floors": failed, "total_floors": len(floors)}},
                )
                return

            rows = dedupe_rows(all_rows)
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("delete from poi_index")
                    await conn.executemany(
                        "insert into poi_index"
                        " (entity_id, name, name_lower, poi_type, chat_link,"
                        "  map_name, continent_name)"
                        " values ($1, $2, $3, $4, $5, $6, $7)",
                        [
                            (r.entity_id, r.name, r.name.lower(), r.poi_type,
                             r.chat_link, r.map_name, r.continent_name)
                            for r in rows
                        ],
                    )
                    await conn.execute(
                        "update name_index_meta set populated = true,"
                        " indexed_count = $2, build_id = $3, updated_at = now()"
                        " where kind = $1",
                        _KIND,
                        len(floors),
                        target_build,
                    )
            logger.info(
                "poi index warm complete",
                extra={"data": {"pois": len(rows), "build": target_build}},
            )
        except Exception:
            logger.exception("poi index warm failed")
