"""MCP tool registration for the wiki — LLM-facing docstrings live here only."""

from __future__ import annotations

from typing import Awaitable, TypeVar

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from gw2mcp.mcpserver.deps import DepsHolder
from gw2mcp.mcpserver.wiki_client import WikiError

T = TypeVar("T")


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
        deps = await holder.get()
        return await _guard(deps.wiki.search(query, min(max(limit, 1), 20)))

    @mcp.tool
    async def wiki_get_page(title: str) -> dict:
        """Fetch a Guild Wars 2 wiki page as cleaned plain text.

        Returns {title, url, text, truncated}. Infobox stats are preserved as
        "name: value" lines. Redirects are followed. If `truncated` is true,
        the page was cut at a size limit. Cite the returned url when you use
        facts from this page.
        """
        deps = await holder.get()
        return await _guard(deps.wiki.get_page(title))
