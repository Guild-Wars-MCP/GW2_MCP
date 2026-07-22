"""The agentic answer loop (spec §6.1).

question in -> Anthropic tool-use loop over MCP tools -> Answer{text, citations,
trace} out. Stateless per call: fresh conversation, trace, and executor each
time, so concurrent Discord invocations are safe later without touching this
file. Hard limits: max_tool_rounds LLM/tool rounds, answer_timeout_s wall clock.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Callable

from anthropic import AsyncAnthropic

from gw2mcp.agent.costs import compute_cost
from gw2mcp.agent.mcp_client import AgentMcpClient
from gw2mcp.agent.prompts import CURRENT_SYSTEM_PROMPT
from gw2mcp.agent.toolcall import AgentToolExecutor
from gw2mcp.agent.tracelog import persist_run_trace, write_json_line
from gw2mcp.agent.types import Answer, Citation, LLMCallRecord, RunTrace, UserContext
from gw2mcp.common.db import create_pool
from gw2mcp.common.settings import Settings

logger = logging.getLogger(__name__)

_SOURCES_RE = re.compile(r"<sources>\s*(\[.*?\])\s*</sources>", re.DOTALL)

_TIMEOUT_TEXT = (
    "Sorry — I couldn't finish researching that within my time limit. "
    "Try a more specific question, or check the wiki directly."
)
_REFUSAL_TEXT = "Sorry — I can't help with that request."

_WRAPUP_NOTE = (
    "You have reached the tool-call limit for this question. Using only the "
    "information already gathered above, either answer the question now (with "
    "citations) or briefly explain that you couldn't find the answer."
)


class AgentCore:
    def __init__(
        self,
        settings: Settings,
        mcp_client_factory: Callable[[], AgentMcpClient],
        anthropic_client: AsyncAnthropic | None = None,
    ) -> None:
        self._settings = settings
        self._client_factory = mcp_client_factory
        self._anthropic = anthropic_client or AsyncAnthropic(
            api_key=settings.anthropic_api_key or None
        )
        self._pool = None
        self._pool_failed = False
        self._pool_lock = asyncio.Lock()

    async def ask(self, question: str, user_context: UserContext | None = None) -> Answer:
        user = user_context or UserContext()
        trace = RunTrace(
            question=question,
            model_id=self._settings.model_id,
            user_id=user.user_id,
            guild_id=user.guild_id,
        )
        start = time.monotonic()
        deadline = start + self._settings.answer_timeout_s
        text: str | None = None
        citations: list[Citation] = []

        try:
            async with self._client_factory() as client:
                tools = await client.list_anthropic_tools()
                executor = AgentToolExecutor(client, trace, user)
                messages: list[dict] = [{"role": "user", "content": question}]

                for round_no in range(self._settings.max_tool_rounds):
                    resp = await self._llm_call(messages, tools, trace, deadline)
                    if resp is None:
                        trace.timed_out = True
                        break
                    trace.rounds_used = round_no + 1
                    if resp.stop_reason == "refusal":
                        text = _REFUSAL_TEXT
                        break
                    tool_uses = [b for b in resp.content if b.type == "tool_use"]
                    if not tool_uses:
                        text, citations = self._finalize(resp, executor)
                        break
                    # Pass content blocks back unchanged (required for models
                    # with adaptive thinking); executor converts failures into
                    # is_error tool_results instead of crashing the run.
                    messages.append({"role": "assistant", "content": resp.content})
                    results = await self._execute_tools(executor, tool_uses, deadline)
                    if results is None:
                        trace.timed_out = True
                        break
                    messages.append({"role": "user", "content": results})
                else:
                    trace.hit_round_cap = True

                if text is None and not trace.timed_out:
                    # Round cap reached: one final answer-or-decline call, no tools.
                    messages.append({"role": "user", "content": _WRAPUP_NOTE})
                    resp = await self._llm_call(
                        messages, tools, trace, deadline, tool_choice={"type": "none"}
                    )
                    if resp is None:
                        trace.timed_out = True
                    elif resp.stop_reason == "refusal":
                        text = _REFUSAL_TEXT
                    else:
                        text, citations = self._finalize(resp, executor)

                if text is None:
                    text = _TIMEOUT_TEXT
                    citations = list(executor.citations_seen)
        except Exception as exc:
            logger.exception("agent run failed", extra={"data": {"run_id": trace.run_id}})
            trace.error = f"{type(exc).__name__}: {exc}"
            text = "Sorry — something went wrong while answering. Please try again."
            citations = []
        finally:
            trace.latency_ms = int((time.monotonic() - start) * 1000)
            trace.cost_usd = compute_cost(
                trace.model_id, trace.input_tokens, trace.output_tokens
            )
            if trace.cost_usd is None and trace.llm_calls:
                logger.warning(
                    "no pricing for model; cost not computed",
                    extra={"data": {"model_id": trace.model_id}},
                )
            await self._record(trace)

        return Answer(text=text, citations=citations, trace=trace)

    async def _execute_tools(
        self, executor: AgentToolExecutor, tool_uses: list, deadline: float
    ) -> list[dict] | None:
        """Run one round's tool calls concurrently, bounded by the wall clock.

        Returns None on deadline breach (the run's history then ends with a
        dangling tool_use, which is fine — no further LLM call is made on the
        timeout path). The wiki rate limiter still serializes wiki traffic
        under the hood, so concurrency here never violates politeness.
        """
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            return await asyncio.wait_for(
                asyncio.gather(*(executor.execute(tu) for tu in tool_uses)),
                timeout=remaining,
            )
        except asyncio.TimeoutError:
            return None

    async def _llm_call(
        self,
        messages: list[dict],
        tools: list[dict],
        trace: RunTrace,
        deadline: float,
        tool_choice: dict | None = None,
    ):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        kwargs: dict = {
            "model": self._settings.model_id,
            "max_tokens": self._settings.max_tokens,
            "system": CURRENT_SYSTEM_PROMPT,
            "tools": tools,
            "messages": messages,
        }
        if self._settings.thinking == "adaptive":
            kwargs["thinking"] = {"type": "adaptive"}
        if self._settings.effort:
            kwargs["output_config"] = {"effort": self._settings.effort}
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
        call_start = time.monotonic()
        try:
            resp = await asyncio.wait_for(
                self._anthropic.messages.create(**kwargs), timeout=remaining
            )
        except asyncio.TimeoutError:
            return None
        duration_ms = int((time.monotonic() - call_start) * 1000)
        trace.llm_calls.append(
            LLMCallRecord(
                input_tokens=resp.usage.input_tokens,
                output_tokens=resp.usage.output_tokens,
                duration_ms=duration_ms,
            )
        )
        return resp

    def _finalize(self, resp, executor: AgentToolExecutor) -> tuple[str, list[Citation]]:
        raw = "".join(b.text for b in resp.content if b.type == "text")
        claimed: list[Citation] = []
        match = _SOURCES_RE.search(raw)
        if match:
            try:
                claimed = [
                    Citation(title=c.get("title", ""), url=c.get("url", ""))
                    for c in json.loads(match.group(1))
                    if isinstance(c, dict)
                ]
            except json.JSONDecodeError:
                claimed = []
            raw = _SOURCES_RE.sub("", raw)

        # Grounding by construction: a citation survives only if the page was
        # actually fetched this run. If the model claimed nothing usable but
        # did read pages, fall back to the fetched set.
        fetched = executor.citations_seen
        fetched_urls = {c.url for c in fetched}
        confirmed = [c for c in claimed if c.url in fetched_urls]
        citations = confirmed or list(fetched)
        return raw.strip(), citations

    async def _record(self, trace: RunTrace) -> None:
        try:
            write_json_line(trace, self._settings.run_log_path)
        except Exception:
            logger.exception("failed to write run log line")
        pool = await self._get_pool()
        if pool is not None:
            await persist_run_trace(pool, trace)

    async def _get_pool(self):
        if self._pool is None and not self._pool_failed:
            async with self._pool_lock:
                if self._pool is None and not self._pool_failed:
                    try:
                        self._pool = await create_pool(
                            self._settings.database_url, max_size=2
                        )
                    except Exception:
                        self._pool_failed = True
                        logger.exception("run-trace DB unavailable; JSONL logging only")
        return self._pool

    async def aclose(self) -> None:
        if self._pool is not None:
            await self._pool.close()
