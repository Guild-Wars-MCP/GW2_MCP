"""The MCP layer end to end over the real in-memory transport: tool discovery,
call round-trips, and typed-error -> MCP error conversion."""

import asyncio
import contextlib

import pytest
import respx
from fastmcp import Client

from gw2mcp.mcpserver.app import build_auth, create_server
from gw2mcp.mcpserver.deps import _start_sweeper_task
from gw2mcp.mcpserver.gw2api_tools import MAX_NAME_CHARS
from gw2mcp.mcpserver.wiki_tools import MAX_QUERY_CHARS

WIKI_API = "https://wiki.guildwars2.com/api.php"

EXPECTED_TOOLS = {
    "wiki_search",
    "wiki_get_page",
    "get_event_timer",
    "search_items",
    "get_item",
    "get_item_prices",
    "search_skills",
    "get_skill",
    "get_build_id",
    "get_daily_fractals",
    "search_waypoints",
    "account_info",
    "find_recipes_for_item",
    "get_recipe",
    "my_account",
    "my_storage",
    "my_characters",
    "my_unlocks",
    "my_progress",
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


@respx.mock
async def test_search_waypoints_roundtrip(server_deps):
    respx.get("https://api.guildwars2.com/v2/build").respond(json={"id": 155000})
    server = create_server(server_deps)
    async with Client(server) as client:
        result = await client.call_tool("search_waypoints", {"name": "mabon"})
    assert result.data["status"] == "ok"
    assert result.data["matches"][0]["chat_link"] == "[&BDoBAAA=]"


@respx.mock
async def test_get_event_timer_roundtrip(server_deps):
    respx.get(WIKI_API).respond(
        json={
            "parse": {
                "title": "Widget:Event timer/data.json",
                "wikitext": {
                    "*": (
                        '{"config": {"version": "v5.2"}, "events": {"eod-de": '
                        '{"category": "End of Dragons", "name": "Dragon\'s End", '
                        '"segments": {"1": {"name": "The Battle for the Jade Sea", '
                        '"chatlink": "[&BKIMAAA=]"}}, '
                        '"sequences": {"partial": [], "pattern": [{"r": 1, "d": 60}, {"r": 0, "d": 60}]}}}}'
                    )
                },
            }
        }
    )
    server = create_server(server_deps)
    async with Client(server) as client:
        result = await client.call_tool(
            "get_event_timer", {"query": "jade sea", "count": 2}
        )
    (match,) = result.data["matches"]
    assert match["event"] == "The Battle for the Jade Sea"
    assert len(match["occurrences"]) >= 2
    assert all(isinstance(o["start_unix"], int) for o in match["occurrences"])


@respx.mock
async def test_get_event_timer_no_match_lists_zones(server_deps):
    respx.get(WIKI_API).respond(
        json={
            "parse": {
                "title": "Widget:Event timer/data.json",
                "wikitext": {
                    "*": (
                        '{"config": {"version": "v5.2"}, "events": {"eod-de": '
                        '{"category": "End of Dragons", "name": "Dragon\'s End", '
                        '"segments": {"1": {"name": "X"}}, '
                        '"sequences": {"partial": [], "pattern": [{"r": 1, "d": 120}]}}}}'
                    )
                },
            }
        }
    )
    server = create_server(server_deps)
    async with Client(server) as client:
        with pytest.raises(Exception, match="Dragon's End"):
            await client.call_tool("get_event_timer", {"query": "nope nope"})


# --- Task 17: tool-argument bounds -----------------------------------------

WIKI_QUERY_TOOLS = [
    ("wiki_search", "query"),
    ("wiki_get_page", "title"),
    ("get_event_timer", "query"),
]


@pytest.mark.parametrize("tool, arg", WIKI_QUERY_TOOLS)
@respx.mock
async def test_wiki_tool_arg_over_limit_raises_before_http(server_deps, tool, arg):
    """No respx route is registered at all: if the bound check didn't fire
    before the wiki HTTP call, the unmatched request would raise a respx
    error instead of the clean, generic ToolError asserted here."""
    server = create_server(server_deps)
    async with Client(server) as client:
        with pytest.raises(Exception, match="too long"):
            await client.call_tool(tool, {arg: "q" * (MAX_QUERY_CHARS + 1)})


@respx.mock
async def test_wiki_search_query_at_limit_passes(server_deps):
    respx.get(WIKI_API).respond(json={"query": {"search": []}})
    server = create_server(server_deps)
    async with Client(server) as client:
        result = await client.call_tool("wiki_search", {"query": "q" * MAX_QUERY_CHARS})
    assert result.data == []


@respx.mock
async def test_wiki_get_page_title_at_limit_passes(server_deps):
    respx.get(WIKI_API).respond(
        json={"parse": {"title": "X", "wikitext": {"*": "some text"}}}
    )
    server = create_server(server_deps)
    async with Client(server) as client:
        result = await client.call_tool("wiki_get_page", {"title": "t" * MAX_QUERY_CHARS})
    assert result.data["title"] == "X"


@respx.mock
async def test_get_event_timer_query_at_limit_passes(server_deps):
    # A 300-char query can't literally be a substring of any real zone/event
    # name, so it legitimately falls through to EventTimerNoMatch — proving
    # the length check let it through to the real matching logic rather than
    # rejecting it as "too long".
    respx.get(WIKI_API).respond(
        json={
            "parse": {
                "title": "Widget:Event timer/data.json",
                "wikitext": {
                    "*": '{"config": {"version": "v5.2"}, "events": {"eod-de": '
                    '{"category": "End of Dragons", "name": "Dragon\'s End", '
                    '"segments": {"1": {"name": "X"}}, '
                    '"sequences": {"partial": [], "pattern": [{"r": 1, "d": 120}]}}}}'
                },
            }
        }
    )
    server = create_server(server_deps)
    async with Client(server) as client:
        with pytest.raises(Exception, match="no event or zone matched"):
            await client.call_tool(
                "get_event_timer", {"query": "q" * MAX_QUERY_CHARS}
            )


async def test_wiki_search_query_unicode_boundary(server_deps):
    """len() counts codepoints, matching Postgres char_length — 300 emoji
    (each one codepoint) is exactly at the limit; 301 is over."""
    server = create_server(server_deps)
    async with Client(server) as client:
        with respx.mock:
            respx.get(WIKI_API).respond(json={"query": {"search": []}})
            result = await client.call_tool(
                "wiki_search", {"query": "\U0001f600" * MAX_QUERY_CHARS}
            )
            assert result.data == []
        with pytest.raises(Exception, match="too long"):
            await client.call_tool(
                "wiki_search", {"query": "\U0001f600" * (MAX_QUERY_CHARS + 1)}
            )


NAME_SEARCH_TOOLS = ["search_items", "search_skills", "search_waypoints"]


@pytest.mark.parametrize("tool", NAME_SEARCH_TOOLS)
async def test_name_search_over_limit_raises_before_db(
    server_deps, name_index, poi_index, tool
):
    server = create_server(server_deps)
    async with Client(server) as client:
        with pytest.raises(Exception, match="too long"):
            await client.call_tool(tool, {"name": "n" * (MAX_NAME_CHARS + 1)})
    assert name_index.status_calls == []
    assert name_index.lookup_calls == []
    assert poi_index.status_calls == []
    assert poi_index.lookup_calls == []


async def test_search_items_name_at_limit_passes(server_deps):
    server = create_server(server_deps)
    async with Client(server) as client:
        result = await client.call_tool("search_items", {"name": "n" * MAX_NAME_CHARS})
    assert result.data["status"] == "ok"


async def test_search_skills_name_at_limit_passes(server_deps):
    server = create_server(server_deps)
    async with Client(server) as client:
        result = await client.call_tool("search_skills", {"name": "n" * MAX_NAME_CHARS})
    assert result.data["status"] == "ok"


@respx.mock
async def test_search_waypoints_name_at_limit_passes(server_deps):
    respx.get("https://api.guildwars2.com/v2/build").respond(json={"id": 155000})
    server = create_server(server_deps)
    async with Client(server) as client:
        result = await client.call_tool(
            "search_waypoints", {"name": "n" * MAX_NAME_CHARS}
        )
    assert result.data["status"] == "ok"


def test_build_auth_disabled_returns_none(settings):
    assert build_auth(settings) is None


def test_build_auth_enabled_but_unconfigured_raises(settings):
    settings.mcp_auth_enabled = True
    with pytest.raises(ValueError):
        build_auth(settings)


def test_build_auth_configured_returns_provider(settings):
    settings.mcp_auth_enabled = True
    settings.authkit_domain = "https://x.authkit.app"
    settings.public_base_url = "https://gw2.example.com"
    assert build_auth(settings) is not None


GW2_API = "https://api.guildwars2.com/v2"


@respx.mock
async def test_recipe_tools_roundtrip(server_deps):
    respx.get(f"{GW2_API}/build").respond(json={"id": 155000})
    respx.get(f"{GW2_API}/recipes/search", params={"output": "46742"}).respond(json=[7319])
    respx.get(f"{GW2_API}/recipes/7319").respond(
        json={"id": 7319, "output_item_id": 46742, "disciplines": ["Weaponsmith"],
              "min_rating": 450, "ingredients": [{"item_id": 19685, "count": 50}]}
    )
    respx.get(f"{GW2_API}/items", params={"ids": "19685,46742"}).respond(
        json=[{"id": 19685, "name": "Mithril Ingot"}, {"id": 46742, "name": "Spiritwood Plank"}]
    )
    server = create_server(server_deps)
    async with Client(server) as client:
        found = await client.call_tool("find_recipes_for_item", {"item_id": 46742})
        assert found.data["recipe_ids"] == [7319]
        recipe = await client.call_tool("get_recipe", {"recipe_id": 7319})
    assert recipe.data["output_item"]["name"] == "Spiritwood Plank"
    assert recipe.data["ingredients"][0] == {"item_id": 19685, "name": "Mithril Ingot", "count": 50}


# --- Task 7 review fix: start_sweeper avoids a duplicate in-process sweeper -


def test_create_server_default_start_sweeper_is_true(server_deps):
    """The stdio/HTTP gw2mcp-server entrypoint calls create_server() with no
    start_sweeper argument at all — it must keep running its own sweeper."""
    server = create_server(server_deps)
    assert server._gw2mcp_deps_holder._start_sweeper is True


def test_create_server_start_sweeper_false_threads_into_holder(server_deps):
    """mcp_client.build_client_factory's in-process branch passes
    start_sweeper=False (the embedding Discord bot already runs the
    process-wide sweeper) — confirm create_server actually plumbs the flag
    through to the DepsHolder that will decide whether to start one."""
    server = create_server(server_deps, start_sweeper=False)
    assert server._gw2mcp_deps_holder._start_sweeper is False


async def test_start_sweeper_task_creates_a_task_by_default(settings):
    task = _start_sweeper_task(None, settings, start_sweeper=True)
    try:
        assert isinstance(task, asyncio.Task)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_start_sweeper_task_suppressed_creates_no_task(settings):
    assert _start_sweeper_task(None, settings, start_sweeper=False) is None
