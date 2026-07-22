"""The MCP layer end to end over the real in-memory transport: tool discovery,
call round-trips, and typed-error -> MCP error conversion."""

import pytest
import respx
from fastmcp import Client

from gw2mcp.mcpserver.app import create_server

WIKI_API = "https://wiki.guildwars2.com/api.php"

EXPECTED_TOOLS = {
    "wiki_search",
    "wiki_get_page",
    "search_items",
    "get_item",
    "get_item_prices",
    "search_skills",
    "get_skill",
    "get_build_id",
    "get_daily_fractals",
}


async def test_all_tools_registered(server_deps):
    server = create_server(server_deps)
    async with Client(server) as client:
        tools = await client.list_tools()
    assert {t.name for t in tools} == EXPECTED_TOOLS
    for tool in tools:
        assert tool.description, f"{tool.name} has no LLM-facing description"


@respx.mock
async def test_wiki_get_page_roundtrip(server_deps):
    respx.get(WIKI_API).respond(
        json={"parse": {"title": "Skyscale", "wikitext": {"*": "The '''skyscale''' is a mount."}}}
    )
    server = create_server(server_deps)
    async with Client(server) as client:
        result = await client.call_tool("wiki_get_page", {"title": "Skyscale"})
    assert result.data["title"] == "Skyscale"
    assert "skyscale" in result.data["text"]


@respx.mock
async def test_tool_error_surfaces_honestly(server_deps):
    respx.get(WIKI_API).respond(
        json={"error": {"code": "missingtitle", "info": "no such page"}}
    )
    server = create_server(server_deps)
    async with Client(server) as client:
        with pytest.raises(Exception, match="not found"):
            await client.call_tool("wiki_get_page", {"title": "Nope"})
