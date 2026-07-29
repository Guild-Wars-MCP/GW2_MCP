"""Agent loop end to end, provider-agnostic: a scripted FakeProvider drives the
loop while respx mocks the wiki; the MCP server runs over the real in-memory
transport. Provider wire formats are covered by tests/test_provider_*.py."""

import json
import uuid as uuid_mod
from pathlib import Path

import httpx
import pytest
import respx

from gw2mcp.agent import tracelog
from gw2mcp.agent.core import AgentCore
from gw2mcp.agent.mcp_client import AgentMcpClient
from gw2mcp.agent.types import Answer, LLMResponse, REFUSAL_TEXT, RunTrace, ToolCall, Usage
from gw2mcp.mcpserver.app import create_server

from conftest import FakeProvider, llm_refusal, llm_text, llm_tool_use

WIKI_API = "https://wiki.guildwars2.com/api.php"

PAGE_JSON = {
    "parse": {"title": "Skyscale", "wikitext": {"*": "The '''skyscale''' is a flying mount."}}
}

FINAL_TEXT = (
    "The skyscale is a flying mount. "
    '<sources>[{"title": "Skyscale", "url": "https://wiki.guildwars2.com/wiki/Skyscale"},'
    ' {"title": "Hallucinated", "url": "https://wiki.guildwars2.com/wiki/Never_Fetched"}]</sources>'
)


def _core(settings, server_deps, provider: FakeProvider) -> AgentCore:
    server = create_server(server_deps)
    return AgentCore(
        settings,
        lambda: AgentMcpClient.from_inmemory(server),
        provider=provider,
    )


@respx.mock
async def test_tool_round_then_grounded_answer(settings, server_deps):
    respx.get(WIKI_API).respond(json=PAGE_JSON)
    provider = FakeProvider([llm_tool_use(), llm_text(FINAL_TEXT)])

    core = _core(settings, server_deps, provider)
    try:
        answer = await core.ask("How do I get a skyscale?")
    finally:
        await core.aclose()

    assert "flying mount" in answer.text
    assert "<sources>" not in answer.text
    # Grounding by construction: the hallucinated citation is dropped, the
    # actually-fetched page survives.
    assert [c.url for c in answer.citations] == ["https://wiki.guildwars2.com/wiki/Skyscale"]

    trace = answer.trace
    assert trace.provider == "anthropic"
    assert trace.rounds_used == 2
    assert [t.name for t in trace.tool_calls] == ["wiki_get_page"]
    assert trace.input_tokens == 2000 and trace.output_tokens == 400
    assert trace.cost_usd is not None and trace.cost_usd > 0
    assert not trace.timed_out and not trace.hit_round_cap

    # The loop treats history entries as opaque: round 2's history must contain
    # the provider's raw_message and its tool_result encoding, verbatim.
    second_history = provider.sent_histories[1]
    assert second_history[1] == llm_tool_use().raw_message
    assert second_history[2]["role"] == "tool_result"

    log_lines = Path(settings.run_log_path).read_text().strip().splitlines()
    last = json.loads(log_lines[-1])
    assert last["run_id"] == trace.run_id
    assert last["provider"] == "anthropic"


@respx.mock
async def test_progress_callback_fires_once_per_tool_round(settings, server_deps):
    respx.get(WIKI_API).respond(json=PAGE_JSON)
    provider = FakeProvider([llm_tool_use(), llm_tool_use(), llm_text(FINAL_TEXT)])
    events = []

    async def on_progress(progress):
        events.append(progress)

    core = _core(settings, server_deps, provider)
    try:
        answer = await core.ask("How do I get a skyscale?", on_progress=on_progress)
    finally:
        await core.aclose()

    assert "flying mount" in answer.text
    assert [e.round_no for e in events] == [1, 2]
    assert events[0].max_rounds == settings.max_tool_rounds
    assert events[0].tool_calls == [("wiki_get_page", {"title": "Skyscale"})]
    # Fires before the round's tools execute: round 1 has read nothing yet,
    # round 2 has round 1's page.
    assert events[0].pages_read == 0
    assert events[1].pages_read == 1


@respx.mock
async def test_progress_callback_error_never_breaks_answer(settings, server_deps):
    respx.get(WIKI_API).respond(json=PAGE_JSON)
    provider = FakeProvider([llm_tool_use(), llm_text(FINAL_TEXT)])

    async def on_progress(progress):
        raise RuntimeError("progress boom")

    core = _core(settings, server_deps, provider)
    try:
        answer = await core.ask("How do I get a skyscale?", on_progress=on_progress)
    finally:
        await core.aclose()

    assert "flying mount" in answer.text
    assert answer.trace.error is None


async def test_no_progress_events_for_text_only_answer(settings, server_deps):
    provider = FakeProvider([llm_text("Just an answer. <sources>[]</sources>")])
    events = []

    async def on_progress(progress):
        events.append(progress)

    core = _core(settings, server_deps, provider)
    try:
        await core.ask("q", on_progress=on_progress)
    finally:
        await core.aclose()

    assert events == []


@respx.mock
async def test_round_cap_triggers_wrapup_answer(settings, server_deps):
    respx.get(WIKI_API).respond(json=PAGE_JSON)
    provider = FakeProvider(
        [llm_tool_use()] * settings.max_tool_rounds,
        wrapup_response=llm_text("Best partial answer. <sources>[]</sources>"),
    )

    core = _core(settings, server_deps, provider)
    try:
        answer = await core.ask("Endless question")
    finally:
        await core.aclose()

    assert answer.trace.hit_round_cap
    assert answer.trace.rounds_used == settings.max_tool_rounds
    assert answer.text == "Best partial answer."
    # Model claimed no sources; fall back to the pages actually fetched.
    assert answer.citations and answer.citations[0].title == "Skyscale"


@respx.mock
async def test_wall_clock_bounds_tool_execution(settings, server_deps):
    """Spec §6.1: the 60s wall clock is hard — it must also bound tool calls,
    not just LLM calls."""
    import asyncio
    import time

    fast_settings = settings.model_copy(update={"answer_timeout_s": 0.3})

    async def slow_wiki(request):
        await asyncio.sleep(5.0)
        return httpx.Response(200, json=PAGE_JSON)

    respx.get(WIKI_API).mock(side_effect=slow_wiki)
    provider = FakeProvider([llm_tool_use()])

    core = _core(fast_settings, server_deps, provider)
    start = time.monotonic()
    try:
        answer = await core.ask("slow question")
    finally:
        await core.aclose()

    assert answer.trace.timed_out
    assert time.monotonic() - start < 2.0  # bounded far below the tool's 5s sleep
    assert "time limit" in answer.text


async def test_refusal_stop_reason_handled(settings, server_deps):
    provider = FakeProvider([llm_refusal()])

    core = _core(settings, server_deps, provider)
    try:
        answer = await core.ask("something the classifier declined")
    finally:
        await core.aclose()

    assert "can't help" in answer.text
    assert answer.citations == []


@respx.mock
async def test_tool_failure_becomes_is_error_result(settings, server_deps):
    respx.get(WIKI_API).respond(
        json={"error": {"code": "missingtitle", "info": "no such page"}}
    )
    provider = FakeProvider(
        [
            llm_tool_use(arguments={"title": "Nonexistent Page"}),
            llm_text("I couldn't find that page. <sources>[]</sources>"),
        ]
    )

    core = _core(settings, server_deps, provider)
    try:
        answer = await core.ask("Tell me about Nonexistent Page")
    finally:
        await core.aclose()

    assert answer.trace.tool_calls[0].is_error
    assert "couldn't find" in answer.text
    assert answer.trace.error is None  # tool failure degrades the run, never crashes it


class FakeMcpClient:
    """Duck-typed AgentMcpClient stand-in (async context manager +
    list_tool_schemas + call_tool) that counts dispatched call_tool
    invocations instead of hitting the real in-memory server — lets the
    per-round fan-out cap test assert directly on how many tool calls the
    executor actually ran, independent of any particular tool's behavior."""

    def __init__(self) -> None:
        self.call_count = 0

    async def __aenter__(self) -> "FakeMcpClient":
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def list_tool_schemas(self) -> list[dict]:
        return []

    async def call_tool(self, name, arguments, person_id=None) -> str:
        self.call_count += 1
        return json.dumps({"ok": True})


def _llm_multi_tool_use(n: int, name: str = "wiki_get_page") -> LLMResponse:
    """An LLMResponse that fans out `n` tool_use blocks in a single round —
    the shape a model produces when it over-requests past the per-round cap."""
    calls = [ToolCall(id=f"tu_{i}", name=name, arguments={"title": f"Page {i}"}) for i in range(n)]
    return LLMResponse(
        stop_reason="tool_use",
        text="",
        tool_calls=calls,
        usage=Usage(1000, 200),
        raw_message={"role": "assistant", "content": f"<opaque tool_use x{n}>"},
    )


async def test_round_tool_call_cap_executes_only_cap_calls(settings):
    """Task 19: a model that requests more tool calls than
    max_tool_calls_per_round in one round must not corrupt provider history.
    Only the first `cap` calls are dispatched, but every requested call still
    gets exactly one ToolResult — the extras are is_error results naming the
    round budget instead of silently missing entries."""
    requested = 12
    cap = settings.max_tool_calls_per_round
    assert cap == 8
    provider = FakeProvider(
        [_llm_multi_tool_use(requested), llm_text("Done. <sources>[]</sources>")]
    )
    fake_client = FakeMcpClient()

    core = AgentCore(settings, lambda: fake_client, provider=provider)
    try:
        answer = await core.ask("give me lots of pages")
    finally:
        await core.aclose()

    # Only the first `cap` calls actually reached the MCP client.
    assert fake_client.call_count == cap

    # Provider history stays valid: exactly one result per requested call.
    second_history = provider.sent_histories[1]
    tool_results = [m for m in second_history if m.get("role") == "tool_result"]
    assert len(tool_results) == requested

    extra_results = tool_results[cap:]
    assert len(extra_results) == requested - cap
    assert all(r["is_error"] for r in extra_results)
    assert all("round" in r["content"] and "budget" in r["content"] for r in extra_results)

    # The trace records every requested call too, cap-respecting ones and all.
    trace = answer.trace
    assert len(trace.tool_calls) == requested
    assert [t.is_error for t in trace.tool_calls] == [False] * cap + [True] * (requested - cap)


def test_unpriced_model_refuses_to_start(settings, server_deps):
    """Fail-closed budget policy (spec §6.6): an unpriced (provider, model)
    must crash at construction, not run invisibly to the $50 kill-switch."""
    bad = settings.model_copy(update={"model_id": "some-future-model"})
    with pytest.raises(RuntimeError, match="no pricing entry"):
        _core(bad, server_deps, FakeProvider([]))


class RecordingPool:
    """asyncpg.Pool duck-type that just records the query it was given."""

    def __init__(self) -> None:
        self.args: tuple | None = None

    async def execute(self, query, *args) -> None:
        self.args = (query, args)


async def test_persist_run_trace_writes_person_id():
    pool = RecordingPool()
    trace = RunTrace(question="q", model_id="m", person_id=str(uuid_mod.uuid4()))
    await tracelog.persist_run_trace(pool, trace)
    query, args = pool.args
    assert "person_id" in query
    assert args[-1] == uuid_mod.UUID(trace.person_id)


async def test_persist_run_trace_null_person_id():
    pool = RecordingPool()
    await tracelog.persist_run_trace(pool, RunTrace(question="q", model_id="m"))
    _, args = pool.args
    assert args[-1] is None


class StubLazyPool:
    """LazyPool duck-type whose get() hands back a pre-built RecordingPool,
    so AgentCore's normal persistence path (_record -> self._pool.get()) can
    be asserted on without touching Postgres."""

    def __init__(self, pool: RecordingPool) -> None:
        self._pool = pool

    async def get(self) -> RecordingPool:
        return self._pool


async def test_long_question_truncated_in_trace_llm_gets_full(settings, server_deps):
    """Challenge 3 (data retention): the persisted/logged trace.question is
    bounded to trace_question_max_chars, but the LLM still receives the
    untruncated question — only the trace copy is cut."""
    long_question = "q" * 10_000
    provider = FakeProvider([llm_text("Answer. <sources>[]</sources>")])
    recording_pool = RecordingPool()

    server = create_server(server_deps)
    core = AgentCore(
        settings,
        lambda: AgentMcpClient.from_inmemory(server),
        provider=provider,
        pool=StubLazyPool(recording_pool),
    )
    try:
        answer = await core.ask(long_question)
    finally:
        await core.aclose()

    expected = long_question[: settings.trace_question_max_chars]
    assert len(expected) == settings.trace_question_max_chars

    # The provider (i.e. the LLM) saw the FULL question, unmodified.
    assert provider.sent_histories[0][0] == {"role": "user", "content": long_question}

    # The trace object, the Postgres insert args, and the JSONL line all
    # carry the truncated copy.
    assert answer.trace.question == expected

    _, args = recording_pool.args
    assert args[1] == expected

    log_lines = Path(settings.run_log_path).read_text().strip().splitlines()
    last = json.loads(log_lines[-1])
    assert last["question"] == expected


async def test_long_exception_message_truncated_in_trace_error(settings, server_deps):
    """A blown-up run must not persist an unbounded exception string."""

    class BoomProvider:
        def user_message(self, text):
            return {"role": "user", "content": text}

        def tool_result_messages(self, results):
            return []

        async def send(self, *args, **kwargs):
            raise RuntimeError("x" * 5_000)

    core = _core(settings, server_deps, BoomProvider())
    try:
        answer = await core.ask("question")
    finally:
        await core.aclose()

    assert answer.trace.error is not None
    assert len(answer.trace.error) == settings.trace_error_max_chars
    # The marker (exception type) survives the truncation.
    assert answer.trace.error.startswith("RuntimeError: ")


async def test_prior_turns_seed_history_in_order(settings, server_deps):
    provider = FakeProvider([llm_text("Fresh answer.")])
    core = _core(settings, server_deps, provider)
    await core.ask(
        "and in PvP?",
        prior_turns=[("What is a skyscale?", "A flying mount.")],
    )
    assert provider.sent_histories[0] == [
        {"role": "user", "content": "What is a skyscale?"},
        {"role": "assistant", "content": "A flying mount."},
        {"role": "user", "content": "and in PvP?"},
    ]


async def test_no_prior_turns_history_unchanged_from_today(settings, server_deps):
    provider = FakeProvider([llm_text("Answer.")])
    core = _core(settings, server_deps, provider)
    await core.ask("q")
    assert provider.sent_histories[0] == [{"role": "user", "content": "q"}]


def _answer_with_trace(text: str, *, error: str | None = None, timed_out: bool = False) -> Answer:
    trace = RunTrace(question="q", model_id="m", error=error, timed_out=timed_out)
    return Answer(text=text, citations=[], trace=trace)


def test_is_clean_true_for_normal_answer():
    assert _answer_with_trace("All good.").is_clean


def test_is_clean_false_on_error():
    assert not _answer_with_trace("oops", error="RuntimeError: x").is_clean


def test_is_clean_false_on_timeout():
    assert not _answer_with_trace("partial", timed_out=True).is_clean


def test_is_clean_false_on_refusal():
    assert not _answer_with_trace(REFUSAL_TEXT).is_clean


def test_is_clean_false_on_empty_text():
    assert not _answer_with_trace("").is_clean
    assert not _answer_with_trace("   ").is_clean
