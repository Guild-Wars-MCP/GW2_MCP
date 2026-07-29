"""escape_like() and NameIndexRepo.lookup()'s SQL construction (Task 17).

The lazy-warm machinery (status/_warm) needs a real asyncpg pool and is
exercised indirectly via test_gw2api_client.py's FakeNameIndex fixture;
here we only need lookup()'s query text and bind args, so a minimal fake
pool stands in for asyncpg.Pool.
"""

from __future__ import annotations

import pytest

from gw2mcp.mcpserver.nameindex import NameIndexRepo, escape_like


class FakePool:
    """Captures the SQL text and bind args passed to fetch(), so lookup()'s
    query construction can be asserted without a real Postgres connection."""

    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, tuple]] = []

    async def fetch(self, query: str, *args):
        self.calls.append((query, args))
        return self.rows


@pytest.mark.parametrize(
    "term, expected",
    [
        ("100% _luck_", "100\\% \\_luck\\_"),
        ("back\\slash", "back\\\\slash"),
        ("plain text", "plain text"),
        ("%", "\\%"),
        ("_", "\\_"),
    ],
)
def test_escape_like(term, expected):
    assert escape_like(term) == expected


async def test_lookup_escapes_percent_only_search():
    """A bare '%' search must match literally, not the whole table: the
    escaped pattern reaches the SQL as a bind parameter, and the query text
    carries an explicit ESCAPE clause so Postgres treats it that way."""
    pool = FakePool()
    repo = NameIndexRepo(pool, http=None, settings=None)  # type: ignore[arg-type]
    await repo.lookup("item", "%", limit=5)
    query, args = pool.calls[0]
    assert "escape" in query.lower()
    assert escape_like("%") in args
    # the raw (unescaped) needle is still used for the exact-match branch
    assert "%" in args


async def test_lookup_passes_kind_and_limit_through():
    pool = FakePool(rows=[{"entity_id": 1, "name": "Glob of Ectoplasm"}])
    repo = NameIndexRepo(pool, http=None, settings=None)  # type: ignore[arg-type]
    result = await repo.lookup("item", "ecto", limit=7)
    assert result == [{"id": 1, "name": "Glob of Ectoplasm"}]
    _, args = pool.calls[0]
    assert args[0] == "item"
    assert args[-1] == 7
