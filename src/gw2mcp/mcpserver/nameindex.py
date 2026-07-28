"""Lazy name->id index for GW2 API entities (items, skills).

The GW2 v2 API has no fuzzy name search, so we bulk-pull id->name mappings
into Postgres the first time a name lookup is needed. The warm runs as a
background task; lookups made while warming get an honest partial answer
instead of blocking the agent's 60s wall clock (~85k items at polite request
rates takes minutes).
"""

from __future__ import annotations

import asyncio
import logging

import asyncpg
import httpx

from gw2mcp.common.settings import Settings

logger = logging.getLogger(__name__)

_CHUNK = 200
_CONCURRENCY = 5
_ENDPOINTS = {"item": "/items", "skill": "/skills"}


def escape_like(term: str) -> str:
    """Neutralize LIKE metacharacters so user text matches literally.

    Without this, a bare '%' or '_' in a name search would behave as a
    wildcard against the whole table rather than as literal text — reused
    by poi_index.py for the same reason.
    """
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class NameIndexRepo:
    def __init__(self, pool: asyncpg.Pool, http: httpx.AsyncClient, settings: Settings) -> None:
        self._pool = pool
        self._http = http
        self._settings = settings
        self._warm_tasks: dict[str, asyncio.Task] = {}

    async def status(self, kind: str) -> dict:
        row = await self._pool.fetchrow(
            "select populated, indexed_count, total_count from name_index_meta where kind = $1",
            kind,
        )
        if row is None:
            return {"populated": False, "indexed_count": 0, "total_count": None}
        return dict(row)

    async def lookup(self, kind: str, name: str, limit: int = 10) -> list[dict]:
        needle = name.strip().lower()
        pattern = escape_like(needle)
        rows = await self._pool.fetch(
            "select entity_id, name from name_index"
            " where kind = $1 and name_lower = $2"
            " union all"
            " (select entity_id, name from name_index"
            "  where kind = $1 and name_lower like '%' || $3 || '%' escape '\\'"
            "   and name_lower <> $2"
            "  order by length(name_lower) limit $4)"
            " limit $4",
            kind,
            needle,
            pattern,
            limit,
        )
        return [{"id": r["entity_id"], "name": r["name"]} for r in rows]

    def ensure_warm(self, kind: str) -> None:
        """Kick off a background warm for `kind` if one isn't done or running."""
        task = self._warm_tasks.get(kind)
        if task and not task.done():
            return
        self._warm_tasks[kind] = asyncio.create_task(self._warm(kind))

    async def _warm(self, kind: str) -> None:
        meta = await self.status(kind)
        if meta["populated"]:
            return
        endpoint = _ENDPOINTS[kind]
        try:
            resp = await self._http.get(f"{self._settings.gw2_api_url}{endpoint}")
            resp.raise_for_status()
            ids: list[int] = resp.json()
            await self._pool.execute(
                "insert into name_index_meta (kind, populated, total_count)"
                " values ($1, false, $2)"
                " on conflict (kind) do update set total_count = $2, updated_at = now()",
                kind,
                len(ids),
            )

            sem = asyncio.Semaphore(_CONCURRENCY)
            indexed = 0

            async def fetch_chunk(chunk: list[int]) -> list[tuple]:
                async with sem:
                    r = await self._http.get(
                        f"{self._settings.gw2_api_url}{endpoint}",
                        params={"ids": ",".join(map(str, chunk))},
                    )
                    if r.status_code != 200:
                        return []
                    return [
                        (kind, e["id"], e["name"], e["name"].lower())
                        for e in r.json()
                        if e.get("name")
                    ]

            chunks = [ids[i : i + _CHUNK] for i in range(0, len(ids), _CHUNK)]
            for batch_start in range(0, len(chunks), 25):
                batch = chunks[batch_start : batch_start + 25]
                results = await asyncio.gather(*(fetch_chunk(c) for c in batch))
                rows = [row for chunk_rows in results for row in chunk_rows]
                if rows:
                    await self._pool.executemany(
                        "insert into name_index (kind, entity_id, name, name_lower)"
                        " values ($1, $2, $3, $4) on conflict (kind, entity_id) do nothing",
                        rows,
                    )
                indexed += len(rows)
                await self._pool.execute(
                    "update name_index_meta set indexed_count = $2, updated_at = now()"
                    " where kind = $1",
                    kind,
                    indexed,
                )

            await self._pool.execute(
                "update name_index_meta set populated = true, indexed_count = $2,"
                " updated_at = now() where kind = $1",
                kind,
                indexed,
            )
            logger.info("name index warm complete", extra={"data": {"kind": kind, "indexed": indexed}})
        except Exception:
            logger.exception("name index warm failed", extra={"data": {"kind": kind}})
