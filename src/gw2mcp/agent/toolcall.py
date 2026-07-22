"""Single choke point for every tool call the agent makes.

Responsibilities: timing + RunTrace records, error -> is_error tool_result
conversion, citation telemetry (which wiki pages were actually fetched), and
the inert v2 seam where per-user account keys would be injected without ever
entering LLM context (spec §7).
"""

from __future__ import annotations

import json
import time

from gw2mcp.agent.mcp_client import AgentMcpClient
from gw2mcp.agent.types import Citation, RunTrace, ToolCallRecord, UserContext

# v2 seam: tools listed here get user-context secrets merged into their
# arguments at execution time. Empty in v1 — nothing is ever injected.
PERSONALIZED_TOOLS: set[str] = set()


def _loggable_args(args: dict) -> dict:
    return {k: v for k, v in args.items() if not k.startswith("_")}


class AgentToolExecutor:
    def __init__(
        self, client: AgentMcpClient, trace: RunTrace, user_context: UserContext
    ) -> None:
        self._client = client
        self._trace = trace
        self._user = user_context
        self.citations_seen: list[Citation] = []

    async def execute(self, tool_use) -> dict:
        """Run one tool_use block; return the matching tool_result block."""
        args = dict(tool_use.input or {})
        if tool_use.name in PERSONALIZED_TOOLS:
            # v2: args["_account_key"] = lookup(self._user) — never logged,
            # never present in the tool's Anthropic-facing input_schema.
            pass

        start = time.monotonic()
        try:
            content = await self._client.call_tool(tool_use.name, args)
            is_error = False
        except Exception as exc:
            content = json.dumps({"error": str(exc)})
            is_error = True
        duration_ms = int((time.monotonic() - start) * 1000)

        self._trace.tool_calls.append(
            ToolCallRecord(
                name=tool_use.name,
                args=_loggable_args(args),
                duration_ms=duration_ms,
                is_error=is_error,
            )
        )

        if not is_error and tool_use.name == "wiki_get_page":
            self._record_citation(content)

        return {
            "type": "tool_result",
            "tool_use_id": tool_use.id,
            "content": content,
            "is_error": is_error,
        }

    def _record_citation(self, content: str) -> None:
        try:
            page = json.loads(content)
            title, url = page.get("title"), page.get("url")
        except (json.JSONDecodeError, AttributeError):
            return
        if title and url and all(c.url != url for c in self.citations_seen):
            self.citations_seen.append(Citation(title=title, url=url))
