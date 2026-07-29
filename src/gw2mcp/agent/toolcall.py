"""Single choke point for every tool call the agent makes.

Responsibilities: timing + RunTrace records, error -> is_error ToolResult
conversion, citation telemetry (which wiki pages were actually fetched), and
the inert v2 seam where per-user account keys would be injected without ever
entering LLM context (spec §7). Provider-neutral: consumes ToolCall, produces
ToolResult; the active LLM provider encodes results onto its own wire.

Account identity flows to tools as MCP request metadata
(gw2mcp.mcpserver.person_context), not a contextvar: a decision spike
(tests/test_person_context.py) found fastmcp's in-memory transport spawns
the server session task at Client.__aenter__, before a per-call contextvar
.set() could take effect, so a contextvar-only design never reached the
tool handler. The executor instead passes person_id straight through to
AgentMcpClient.call_tool on every call.
"""

from __future__ import annotations

import json
import time

from gw2mcp.agent.mcp_client import AgentMcpClient
from gw2mcp.agent.types import Citation, RunTrace, ToolCall, ToolCallRecord, ToolResult, UserContext

# v2 seam: tools listed here get user-context secrets merged into their
# arguments at execution time. Empty in v1 — nothing is ever injected.
PERSONALIZED_TOOLS: set[str] = set()


def loggable_args(args: dict) -> dict:
    """Args safe to surface outside the tool layer: strips the _-prefixed
    injected secrets (v2 seam). Shared by trace records and progress events."""
    return {k: v for k, v in args.items() if not k.startswith("_")}


class AgentToolExecutor:
    def __init__(
        self, client: AgentMcpClient, trace: RunTrace, user_context: UserContext
    ) -> None:
        self._client = client
        self._trace = trace
        self._user = user_context
        self.citations_seen: list[Citation] = []

    async def execute(self, call: ToolCall) -> ToolResult:
        """Run one requested tool call; return its ToolResult."""
        args = dict(call.arguments or {})
        if call.name in PERSONALIZED_TOOLS:
            # v2: args["_account_key"] = lookup(self._user) — never logged,
            # never present in the tool's LLM-facing input_schema.
            pass

        start = time.monotonic()
        try:
            content = await self._client.call_tool(call.name, args, person_id=self._user.person_id)
            is_error = False
        except Exception as exc:
            content = json.dumps({"error": str(exc)})
            is_error = True
        duration_ms = int((time.monotonic() - start) * 1000)

        self._trace.tool_calls.append(
            ToolCallRecord(
                name=call.name,
                args=loggable_args(args),
                duration_ms=duration_ms,
                is_error=is_error,
            )
        )

        if not is_error and call.name == "wiki_get_page":
            self._record_citation(content)

        return ToolResult(call_id=call.id, name=call.name, content=content, is_error=is_error)

    def over_budget_result(self, call: ToolCall, cap: int) -> ToolResult:
        """A tool call the round's fan-out cap dropped before execution.

        Every tool_use the model emits still needs exactly one ToolResult —
        Anthropic/OpenAI history validity depends on it — so a call past
        `max_tool_calls_per_round` gets this instead of silently vanishing.
        Mirrors execute()'s failure path verbatim (same trace record, same
        ToolResult shape) so provider.tool_result_messages() can't tell it
        apart from a normal is_error result; only the tool is never invoked.
        """
        args = dict(call.arguments or {})
        content = json.dumps(
            {"error": f"skipped: this round's tool-call budget ({cap}) was exceeded"}
        )

        self._trace.tool_calls.append(
            ToolCallRecord(
                name=call.name,
                args=loggable_args(args),
                duration_ms=0,
                is_error=True,
            )
        )

        return ToolResult(call_id=call.id, name=call.name, content=content, is_error=True)

    def _record_citation(self, content: str) -> None:
        try:
            page = json.loads(content)
            title, url = page.get("title"), page.get("url")
        except (json.JSONDecodeError, AttributeError):
            return
        if title and url and all(c.url != url for c in self.citations_seen):
            self.citations_seen.append(Citation(title=title, url=url))
