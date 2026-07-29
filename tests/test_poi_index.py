"""PoiIndexRepo.lookup()'s SQL construction (Task 17): reuses nameindex.py's
escape_like() so a '%'/'_' in a waypoint search matches literally.

The warm/status machinery needs a real asyncpg pool and is exercised
indirectly via test_gw2api_client.py's FakePoiIndex fixture; here we only
need lookup()'s query text and bind args, so a minimal fake pool stands in
for asyncpg.Pool.
"""

from __future__ import annotations

from gw2mcp.mcpserver.nameindex import escape_like
from gw2mcp.mcpserver.poi_index import PoiIndexRepo


class FakePool:
    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, tuple]] = []

    async def fetch(self, query: str, *args):
        self.calls.append((query, args))
        return self.rows


async def test_lookup_escapes_percent_only_search():
    """A bare '%' search must match literally, not the whole table."""
    pool = FakePool()
    repo = PoiIndexRepo(pool, http=None, settings=None)  # type: ignore[arg-type]
    await repo.lookup("%", limit=5)
    query, args = pool.calls[0]
    assert "escape" in query.lower()
    assert escape_like("%") in args
    assert "%" in args  # raw needle still used for the exact-match branch


async def test_lookup_passes_limit_through():
    pool = FakePool(
        rows=[
            {
                "name": "Mabon Waypoint",
                "poi_type": "waypoint",
                "chat_link": "[&BDoBAAA=]",
                "map_name": "Caledon Forest",
                "continent_name": "Tyria",
            }
        ]
    )
    repo = PoiIndexRepo(pool, http=None, settings=None)  # type: ignore[arg-type]
    result = await repo.lookup("mabon", limit=3)
    assert result == [
        {
            "name": "Mabon Waypoint",
            "type": "waypoint",
            "chat_link": "[&BDoBAAA=]",
            "map": "Caledon Forest",
            "continent": "Tyria",
        }
    ]
    _, args = pool.calls[0]
    assert args[-1] == 3
