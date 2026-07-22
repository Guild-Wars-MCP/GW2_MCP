"""Terminal REPL adapter — runs the same agent core Discord will use.

    uv run gw2mcp-repl

By default the MCP server runs in-process (in-memory transport). Set
MCP_SERVER_URL in .env to exercise a separately running server over HTTP.
"""

from __future__ import annotations

import asyncio
import logging

from gw2mcp.agent.core import AgentCore
from gw2mcp.agent.mcp_client import AgentMcpClient
from gw2mcp.common.logging import setup_logging
from gw2mcp.common.settings import get_settings


def _client_factory(settings):
    if settings.mcp_server_url:
        url = settings.mcp_server_url
        return lambda: AgentMcpClient.from_http(url)
    from gw2mcp.mcpserver.app import create_server

    server = create_server()
    return lambda: AgentMcpClient.from_inmemory(server)


async def _run() -> None:
    setup_logging(logging.WARNING)
    settings = get_settings()
    core = AgentCore(settings, _client_factory(settings))

    transport = settings.mcp_server_url or "in-memory"
    print(f"GW2 Answers REPL — model={settings.model_id} mcp={transport}")
    print("Ask a Guild Wars 2 question, or 'quit' to exit.\n")

    try:
        while True:
            try:
                question = (await asyncio.to_thread(input, "gw2> ")).strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not question:
                continue
            if question.lower() in {"quit", "exit"}:
                break

            answer = await core.ask(question)
            print(f"\n{answer.text}\n")
            if answer.citations:
                print("Sources:")
                for c in answer.citations:
                    print(f"  - {c.title}: {c.url}")
            t = answer.trace
            cost = f"${t.cost_usd:.4f}" if t.cost_usd is not None else "n/a"
            flags = "".join(
                [" TIMEOUT" if t.timed_out else "", " ROUND-CAP" if t.hit_round_cap else ""]
            )
            print(
                f"\n[{t.latency_ms / 1000:.1f}s | {t.rounds_used} rounds | "
                f"{len(t.tool_calls)} tool calls | "
                f"{t.input_tokens}+{t.output_tokens} tok | {cost}{flags}]\n"
            )
    finally:
        await core.aclose()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
