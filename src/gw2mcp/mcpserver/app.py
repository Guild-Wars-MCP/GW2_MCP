"""FastMCP server assembly.

`create_server()` is consumed three ways:
  - in-memory by the agent core / eval harness / tests (fastmcp Client(server))
  - stdio for local MCP clients (Claude Desktop/Code):   gw2mcp-server
  - streamable HTTP for remote clients (ChatGPT, Gemini): gw2mcp-server --transport http
"""

from __future__ import annotations

from fastmcp import FastMCP
from fastmcp.server.auth.providers.workos import AuthKitProvider

from gw2mcp.auth.workos_link import link_configured
from gw2mcp.common.settings import Settings, get_settings
from gw2mcp.mcpserver.account_routes import (
    account_configured,
    register_account_routes,
    register_account_tool,
)
from gw2mcp.mcpserver.deps import DepsHolder, ServerDeps
from gw2mcp.mcpserver.gw2account_tools import register_gw2account_tools
from gw2mcp.mcpserver.gw2api_tools import register_gw2api_tools
from gw2mcp.mcpserver.link_routes import register_link_routes
from gw2mcp.mcpserver.person_gate import PersonGateMiddleware
from gw2mcp.mcpserver.wiki_tools import register_wiki_tools

INSTRUCTIONS = (
    "Tools for answering Guild Wars 2 questions from authoritative sources: "
    "the official wiki (wiki_search, wiki_get_page, get_event_timer for meta "
    "event / world boss schedules) and the official game API (items, skills, "
    "live trading-post prices, daily fractals, waypoint/POI chat codes via "
    "search_waypoints). Cite wiki page URLs when using wiki content."
    " Users can store a GW2 API key via the /account web page to unlock "
    "account-aware tools (my_account, my_storage, my_characters, my_unlocks, "
    "my_progress) — answers from those tools are personal to the asking user. "
    "Call account_info for the URL, key status, and granted permissions; never "
    "ask users to paste API keys into the chat."
)


def build_auth(settings: Settings) -> AuthKitProvider | None:
    """None (open server) unless MCP_AUTH_ENABLED — then fail-closed: raises
    rather than silently serving open when the AuthKit settings are missing.
    """
    if not settings.mcp_auth_enabled:
        return None
    if not (settings.authkit_domain and settings.public_base_url):
        raise ValueError(
            "MCP_AUTH_ENABLED requires AUTHKIT_DOMAIN and PUBLIC_BASE_URL — refusing to serve open."
        )
    return AuthKitProvider(
        authkit_domain=settings.authkit_domain,
        base_url=settings.public_base_url,
    )


def create_server(
    deps: ServerDeps | None = None,
    *,
    trust_caller_identity: bool = False,
    start_sweeper: bool = True,
) -> FastMCP:
    settings = deps.settings if deps is not None else get_settings()
    auth = build_auth(settings)
    mcp = FastMCP("gw2mcp", instructions=INSTRUCTIONS, auth=auth)
    # Task 7's account-tool registration consumes this: True only for the
    # in-process agent factory (build_client_factory), never HTTP/stdio, so
    # remote callers cannot spoof gw2mcp_person_id request meta.
    mcp._gw2mcp_trust_caller_identity = trust_caller_identity
    # start_sweeper=False: the in-process agent factory (build_client_factory)
    # passes this because its embedding Discord bot already runs the
    # process-wide retention sweeper — see mcp_client.py. The stdio/HTTP
    # gw2mcp-server entrypoint keeps the default True.
    holder = DepsHolder(deps, start_sweeper=start_sweeper)
    # Exposed on the server object for introspection (e.g. tests asserting
    # sweeper config). Not used by /setkey any more — that Discord path was
    # retired in favor of /account (commit d40922c).
    mcp._gw2mcp_deps_holder = holder
    register_wiki_tools(mcp, holder)
    register_gw2api_tools(mcp, holder)
    register_gw2account_tools(mcp, holder)
    register_account_tool(mcp, holder)
    if link_configured(settings):
        register_link_routes(mcp, holder)
    if account_configured(settings):
        register_account_routes(mcp, holder)
    if auth is not None:
        mcp.add_middleware(PersonGateMiddleware(holder))
    return mcp
