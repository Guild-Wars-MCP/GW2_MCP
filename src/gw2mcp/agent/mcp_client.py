"""Agent-side MCP connection: transport constructors + neutral schema listing."""

from __future__ import annotations

import json
from typing import Any, Callable

from fastmcp import Client, FastMCP

from gw2mcp.common.settings import Settings
from gw2mcp.mcpserver.person_context import TRUSTED_PERSON_META_KEY


class AgentMcpClient:
    """Wraps a fastmcp Client. Use as an async context manager per run/session."""

    def __init__(self, client: Client) -> None:
        self._client = client

    @classmethod
    def from_inmemory(cls, server: FastMCP) -> "AgentMcpClient":
        return cls(Client(server))

    @classmethod
    def from_http(cls, url: str) -> "AgentMcpClient":
        return cls(Client(url))

    async def __aenter__(self) -> "AgentMcpClient":
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc) -> None:
        await self._client.__aexit__(*exc)

    async def list_tool_schemas(self) -> list[dict[str, Any]]:
        # MCP tool schemas are already JSON Schema; this neutral
        # {name, description, input_schema} shape is what each LLM provider
        # translates into its own tools wire format.
        tools = await self._client.list_tools()
        return [
            {
                "name": t.name,
                "description": t.description or "",
                "input_schema": t.inputSchema,
            }
            for t in tools
        ]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], person_id: str | None = None
    ) -> str:
        """Execute a tool and return its result as a string for a tool_result block.

        Raises on tool errors (fastmcp raises ToolError when isError is set) —
        the executor converts that into an is_error tool_result. person_id, if
        given, rides along as MCP request metadata (never a tool argument, so
        it never enters LLM context); only servers built with
        trust_caller_identity=True honor it (see person_context.py).
        """
        meta = {TRUSTED_PERSON_META_KEY: person_id} if person_id is not None else None
        result = await self._client.call_tool(name, arguments, meta=meta)
        data = getattr(result, "data", None)
        if data is not None:
            return data if isinstance(data, str) else json.dumps(data, default=str)
        parts = [c.text for c in result.content if hasattr(c, "text")]
        return "\n".join(parts)


def build_client_factory(settings: Settings) -> Callable[[], AgentMcpClient]:
    """The transport policy shared by every local adapter (REPL, Discord):
    HTTP if MCP_SERVER_URL is set, else an in-process server.

    The returned factory also carries an `inmemory_server` attribute — None
    for the HTTP branch, the live FastMCP server for the in-memory branch —
    so in-process callers (the Discord bot's /setkey) can reach the server's
    DepsHolder to invalidate a person's cached account data.
    """
    if settings.mcp_server_url:
        url = settings.mcp_server_url

        def http_factory() -> AgentMcpClient:
            return AgentMcpClient.from_http(url)

        http_factory.inmemory_server = None
        return http_factory

    from gw2mcp.mcpserver.app import create_server

    # start_sweeper=False: the embedding Discord bot runs the process-wide
    # sweeper (see discord_bot.GW2Bot.setup_hook) — a second sweep_forever
    # loop over this in-process server's own ServerDeps would just issue
    # the same DELETEs twice on every cycle (Task 7 review finding).
    server = create_server(trust_caller_identity=True, start_sweeper=False)

    def inmemory_factory() -> AgentMcpClient:
        return AgentMcpClient.from_inmemory(server)

    inmemory_factory.inmemory_server = server
    return inmemory_factory
