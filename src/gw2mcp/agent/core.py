"""The agentic answer loop (spec §6.1).

question in -> LLM tool-use loop over MCP tools -> Answer{text, citations,
trace} out. Stateless per call: fresh conversation, trace, and executor each
time, so concurrent Discord invocations are safe later without touching this
file. Hard limits: max_tool_rounds LLM/tool rounds, answer_timeout_s wall clock.

Provider-agnostic: all wire-format knowledge lives behind the LLMProvider seam
(agent/providers/). The loop only reads LLMResponse fields and treats history
entries as opaque — it appends what the provider hands back and passes the
list to that provider's next send().
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable, Sequence

from gw2mcp.agent.costs import compute_cost
from gw2mcp.agent.mcp_client import AgentMcpClient
from gw2mcp.agent.prompts import CURRENT_SYSTEM_PROMPT
from gw2mcp.agent.providers import LLMProvider, build_provider
from gw2mcp.agent.toolcall import AgentToolExecutor, loggable_args
from gw2mcp.agent.tracelog import persist_run_trace, write_json_line
from gw2mcp.agent.types import (
    Answer,
    Citation,
    LLMCallRecord,
    LLMResponse,
    Progress,
    REFUSAL_TEXT,
    RunTrace,
    ToolCall,
    UserContext,
)
from gw2mcp.common.db import LazyPool
from gw2mcp.common.settings import Settings

logger = logging.getLogger(__name__)

_SOURCES_RE = re.compile(r"<sources>\s*(\[.*?\])\s*</sources>", re.DOTALL)

_TIMEOUT_TEXT = (
    "Sorry — I couldn't finish researching that within my time limit. "
    "Try a more specific question, or check the wiki directly."
)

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
        provider: LLMProvider | None = None,
        pool: LazyPool | None = None,
    ) -> None:
        # Fail-closed budget policy (spec §6.6): an unpriced (provider, model)
        # pair must never spend, so refuse to construct — this crashes the
        # REPL/Discord bot at startup rather than running unbudgeted.
        if compute_cost(settings.llm_provider, settings.model_id, 0, 0) is None:
            raise RuntimeError(
                f"no pricing entry for provider={settings.llm_provider!r} "
                f"model={settings.model_id!r}; add one to agent/costs.py "
                "(fail-closed budget policy, spec §6.6)"
            )
        self._settings = settings
        self._client_factory = mcp_client_factory
        self._provider = provider or build_provider(settings)
        # An injected pool is shared (the Discord adapter's admission gate
        # reads the same run_traces this writes) and owned by the injector.
        self._pool = pool or LazyPool(
            settings.database_url,
            max_size=2,
            forbid_privileged=settings.app_env == "production",
        )
        self._owns_pool = pool is None

    async def ask(
        self,
        question: str,
        user_context: UserContext | None = None,
        *,
        prior_turns: Sequence[tuple[str, str]] | None = None,
        on_progress: Callable[[Progress], Awaitable[None]] | None = None,
    ) -> Answer:
        user = user_context or UserContext()
        trace = RunTrace(
            # Only the trace copy is bounded (Challenge 3, data retention);
            # the LLM still gets the full `question` local below.
            question=question[: self._settings.trace_question_max_chars],
            model_id=self._settings.model_id,
            provider=self._settings.llm_provider,
            user_id=user.user_id,
            guild_id=user.guild_id,
            person_id=user.person_id,
        )
        start = time.monotonic()
        deadline = start + self._settings.answer_timeout_s
        text: str | None = None
        citations: list[Citation] = []

        try:
            async with self._client_factory() as client:
                tools = await client.list_tool_schemas()
                executor = AgentToolExecutor(client, trace, user)
                history: list[Any] = []
                for prev_question, prev_answer in prior_turns or ():
                    history.append(self._provider.user_message(prev_question))
                    history.append(self._provider.assistant_message(prev_answer))
                history.append(self._provider.user_message(question))

                for round_no in range(self._settings.max_tool_rounds):
                    resp = await self._llm_call(history, tools, trace, deadline)
                    if resp is None:
                        trace.timed_out = True
                        break
                    trace.rounds_used = round_no + 1
                    if resp.stop_reason == "refusal":
                        text = REFUSAL_TEXT
                        break
                    if not resp.tool_calls:
                        text, citations = self._finalize(resp, executor)
                        break
                    await self._notify_progress(
                        on_progress, round_no + 1, resp.tool_calls, executor
                    )
                    # raw_message goes back into history unchanged (required
                    # e.g. for Anthropic adaptive-thinking round-trips);
                    # executor converts failures into is_error ToolResults
                    # instead of crashing the run.
                    history.append(resp.raw_message)
                    results = await self._execute_tools(executor, resp.tool_calls, deadline)
                    if results is None:
                        trace.timed_out = True
                        break
                    history.extend(self._provider.tool_result_messages(results))
                else:
                    trace.hit_round_cap = True

                if text is None and not trace.timed_out:
                    # Round cap reached: one final answer-or-decline call, no tools.
                    history.append(self._provider.user_message(_WRAPUP_NOTE))
                    resp = await self._llm_call(
                        history, tools, trace, deadline, tool_choice_none=True
                    )
                    if resp is None:
                        trace.timed_out = True
                    elif resp.stop_reason == "refusal":
                        text = REFUSAL_TEXT
                    else:
                        text, citations = self._finalize(resp, executor)

                if text is None:
                    text = _TIMEOUT_TEXT
                    citations = list(executor.citations_seen)
        except Exception as exc:
            logger.exception("agent run failed", extra={"data": {"run_id": trace.run_id}})
            trace.error = f"{type(exc).__name__}: {exc}"[: self._settings.trace_error_max_chars]
            text = "Sorry — something went wrong while answering. Please try again."
            citations = []
        finally:
            trace.latency_ms = int((time.monotonic() - start) * 1000)
            trace.cost_usd = compute_cost(
                trace.provider, trace.model_id, trace.input_tokens, trace.output_tokens
            )
            if trace.cost_usd is None and trace.llm_calls:
                logger.warning(
                    "no pricing for model; cost not computed",
                    extra={"data": {"provider": trace.provider, "model_id": trace.model_id}},
                )
            await self._record(trace)

        return Answer(text=text, citations=citations, trace=trace)

    async def _notify_progress(
        self,
        on_progress: Callable[[Progress], Awaitable[None]] | None,
        round_no: int,
        tool_calls: list[ToolCall],
        executor: AgentToolExecutor,
    ) -> None:
        """Fire the adapter's progress callback; a broken callback must never
        break an answer."""
        if on_progress is None:
            return
        progress = Progress(
            round_no=round_no,
            max_rounds=self._settings.max_tool_rounds,
            tool_calls=[(tc.name, loggable_args(tc.arguments or {})) for tc in tool_calls],
            pages_read=len(executor.citations_seen),
        )
        try:
            await on_progress(progress)
        except Exception:
            logger.warning("progress callback failed", exc_info=True)

    async def _execute_tools(
        self, executor: AgentToolExecutor, tool_calls: list[ToolCall], deadline: float
    ) -> list | None:
        """Run one round's tool calls concurrently, bounded by the wall clock
        and by max_tool_calls_per_round.

        Only the first `cap` calls are actually dispatched; every extra call
        still gets a result (an is_error one, via executor.over_budget_result)
        instead of being dropped — a model that fans out more tool_use blocks
        than the cap in a single turn must not corrupt provider history with
        a tool_use lacking a matching result.

        Returns None on deadline breach (the run's history then ends with a
        dangling tool call, which is fine — no further LLM call is made on the
        timeout path). The wiki rate limiter still serializes wiki traffic
        under the hood, so concurrency here never violates politeness.
        """
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        cap = self._settings.max_tool_calls_per_round
        capped, extra = tool_calls[:cap], tool_calls[cap:]
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*(executor.execute(tc) for tc in capped)),
                timeout=remaining,
            )
        except asyncio.TimeoutError:
            return None
        return results + [executor.over_budget_result(tc, cap) for tc in extra]

    async def _llm_call(
        self,
        history: list[Any],
        tools: list[dict],
        trace: RunTrace,
        deadline: float,
        tool_choice_none: bool = False,
    ) -> LLMResponse | None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        call_start = time.monotonic()
        try:
            resp = await asyncio.wait_for(
                self._provider.send(
                    history,
                    tools,
                    system_prompt=CURRENT_SYSTEM_PROMPT,
                    tool_choice_none=tool_choice_none,
                ),
                timeout=remaining,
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

    def _finalize(
        self, resp: LLMResponse, executor: AgentToolExecutor
    ) -> tuple[str, list[Citation]]:
        raw = resp.text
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
        pool = await self._pool.get()
        if pool is not None:
            await persist_run_trace(pool, trace)

    async def aclose(self) -> None:
        if self._owns_pool:
            await self._pool.aclose()
