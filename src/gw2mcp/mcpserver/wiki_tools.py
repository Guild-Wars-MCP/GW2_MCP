"""MCP tool registration for the wiki — LLM-facing docstrings live here only."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Awaitable, TypeVar

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from gw2mcp.mcpserver.deps import DepsHolder
from gw2mcp.mcpserver.event_timer import EventTimerNoMatch, next_occurrences
from gw2mcp.mcpserver.wiki_client import WikiError

T = TypeVar("T")

MAX_QUERY_CHARS = 300


async def _guard(coro: Awaitable[T]) -> T:
    try:
        return await coro
    except WikiError as exc:
        raise ToolError(str(exc)) from exc


def register_wiki_tools(mcp: FastMCP, holder: DepsHolder) -> None:
    @mcp.tool
    async def wiki_search(query: str, limit: int = 5) -> list[dict]:
        """Search the official Guild Wars 2 wiki for pages matching a query.

        Returns up to `limit` results with title, url, and a text snippet.
        Use this first when you don't know the exact page title. Reformulate
        the query (official game terms, singular nouns) if results look off.
        """
        if len(query) > MAX_QUERY_CHARS:
            raise ToolError(f"query too long (max {MAX_QUERY_CHARS} characters)")
        deps = await holder.get()
        return await _guard(deps.wiki.search(query, min(max(limit, 1), 20)))

    @mcp.tool
    async def wiki_get_page(title: str) -> dict:
        """Fetch a Guild Wars 2 wiki page as cleaned plain text.

        Returns {title, url, text, truncated}. Infobox stats are preserved as
        "name: value" lines. Skill/trait facts show the wiki's own computed
        values with game-mode labels, e.g. "Damage: 646 (1.6) [PvE]" — the
        flat number is the level-80 exotic tooltip value, the parenthesized
        one the coefficient. Waypoint and point-of-interest listings include
        in-game chat codes like "[&BDoBAAA=]" — relay them verbatim when
        directing a player somewhere. Redirects are followed. If `truncated`
        is true, the page was cut at a size limit. Cite the returned url when
        you use facts from this page.
        """
        if len(title) > MAX_QUERY_CHARS:
            raise ToolError(f"title too long (max {MAX_QUERY_CHARS} characters)")
        deps = await holder.get()
        return await _guard(deps.wiki.get_page(title))

    @mcp.tool
    async def get_event_timer(query: str, count: int = 3) -> dict:
        """Get upcoming start times for GW2 timed events: map meta events,
        world bosses, day/night cycles, and festival activities.

        Use this for any "when is the next X" or schedule question — wiki
        pages render timers with browser JavaScript, so wiki_get_page can
        never see them. `query` matches event, map, or category names (e.g.
        "battle for the jade sea", "tequatl", "dragon's end"). Returns
        matched events with up to `count` upcoming occurrences each:
        start_utc, start_unix (Unix epoch seconds), duration_minutes,
        starts_in_minutes, and in_progress. Matches may also carry `chatlink`,
        an in-game chat code for the event's location (e.g. "[&BKIMAAA=]") —
        relay it verbatim so players can paste it into the game. If nothing
        matches, the error lists valid zone names to retry with.
        """
        if len(query) > MAX_QUERY_CHARS:
            raise ToolError(f"query too long (max {MAX_QUERY_CHARS} characters)")
        deps = await holder.get()
        data = await _guard(deps.wiki.event_timer_data())
        try:
            return next_occurrences(data, query, datetime.now(timezone.utc), count)
        except EventTimerNoMatch as exc:
            raise ToolError(str(exc)) from exc
