"""FastMCP server assembly.

`create_server()` is consumed three ways:
  - in-memory by the agent core / eval harness / tests (fastmcp Client(server))
  - stdio for local MCP clients (Claude Desktop/Code):   gw2mcp-server
  - streamable HTTP for remote clients (ChatGPT, Gemini): gw2mcp-server --transport http
"""

from __future__ import annotations

from fastmcp import FastMCP

from gw2mcp.auth.workos_link import link_configured
from gw2mcp.common.settings import get_settings
from gw2mcp.mcpserver.deps import DepsHolder, ServerDeps
from gw2mcp.mcpserver.gw2api_tools import register_gw2api_tools
from gw2mcp.mcpserver.link_routes import register_link_routes
from gw2mcp.mcpserver.wiki_tools import register_wiki_tools

INSTRUCTIONS = (
    "Tools for answering Guild Wars 2 questions from authoritative sources: "
    "the official wiki (wiki_search, wiki_get_page, get_event_timer for meta "
    "event / world boss schedules) and the official game API (items, skills, "
    "live trading-post prices, daily fractals, waypoint/POI chat codes via "
    "search_waypoints). Cite wiki page URLs when using wiki content."
)


def create_server(deps: ServerDeps | None = None) -> FastMCP:
    settings = deps.settings if deps is not None else get_settings()
    mcp = FastMCP("gw2mcp", instructions=INSTRUCTIONS)
    holder = DepsHolder(deps)
    register_wiki_tools(mcp, holder)
    register_gw2api_tools(mcp, holder)
    if link_configured(settings):
        register_link_routes(mcp, holder)
    return mcp
