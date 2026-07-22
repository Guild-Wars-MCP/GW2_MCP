"""Agent loop end to end, fully offline: respx mocks both the Anthropic API and
the wiki; the MCP server runs over the real in-memory transport."""

import json
from pathlib import Path

import httpx
import respx
from anthropic import AsyncAnthropic

from gw2mcp.agent.core import AgentCore
from gw2mcp.agent.mcp_client import AgentMcpClient
from gw2mcp.mcpserver.app import create_server

ANTHROPIC_API = "https://api.anthropic.com/v1/messages"
WIKI_API = "https://wiki.guildwars2.com/api.php"

PAGE_JSON = {
    "parse": {"title": "Skyscale", "wikitext": {"*": "The '''skyscale''' is a flying mount."}}
}

FINAL_TEXT = (
    "The skyscale is a flying mount. "
    '<sources>[{"title": "Skyscale", "url": "https://wiki.guildwars2.com/wiki/Skyscale"},'
    ' {"title": "Hallucinated", "url": "https://wiki.guildwars2.com/wiki/Never_Fetched"}]</sources>'
)


def _msg(content: list[dict], stop_reason: str) -> dict:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5",
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 200},
    }


def _tool_use() -> dict:
    return {
        "type": "tool_use",
        "id": "tu_1",
        "name": "wiki_get_page",
        "input": {"title": "Skyscale"},
    }


def _core(settings, server_deps) -> AgentCore:
    server = create_server(server_deps)
    return AgentCore(
        settings,
        lambda: AgentMcpClient.from_inmemory(server),
        anthropic_client=AsyncAnthropic(api_key="test-key"),
    )


@respx.mock
async def test_tool_round_then_grounded_answer(settings, server_deps):
    respx.get(WIKI_API).respond(json=PAGE_JSON)
    responses = iter(
        [
            _msg([_tool_use()], "tool_use"),
            _msg([{"type": "text", "text": FINAL_TEXT}], "end_turn"),
        ]
    )
    respx.post(ANTHROPIC_API).mock(
        side_effect=lambda request: httpx.Response(200, json=next(responses))
    )

    core = _core(settings, server_deps)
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
    assert trace.rounds_used == 2
    assert [t.name for t in trace.tool_calls] == ["wiki_get_page"]
    assert trace.input_tokens == 2000 and trace.output_tokens == 400
    assert trace.cost_usd is not None and trace.cost_usd > 0
    assert not trace.timed_out and not trace.hit_round_cap

    log_lines = Path(settings.run_log_path).read_text().strip().splitlines()
    assert json.loads(log_lines[-1])["run_id"] == trace.run_id


@respx.mock
async def test_round_cap_triggers_wrapup_answer(settings, server_deps):
    respx.get(WIKI_API).respond(json=PAGE_JSON)

    def responder(request):
        body = json.loads(request.content)
        if body.get("tool_choice", {}).get("type") == "none":
            return httpx.Response(
                200,
                json=_msg(
                    [{"type": "text", "text": "Best partial answer. <sources>[]</sources>"}],
                    "end_turn",
                ),
            )
        return httpx.Response(200, json=_msg([_tool_use()], "tool_use"))

    respx.post(ANTHROPIC_API).mock(side_effect=responder)

    core = _core(settings, server_deps)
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
    respx.post(ANTHROPIC_API).respond(json=_msg([_tool_use()], "tool_use"))

    core = _core(fast_settings, server_deps)
    start = time.monotonic()
    try:
        answer = await core.ask("slow question")
    finally:
        await core.aclose()

    assert answer.trace.timed_out
    assert time.monotonic() - start < 2.0  # bounded far below the tool's 5s sleep
    assert "time limit" in answer.text


@respx.mock
async def test_refusal_stop_reason_handled(settings, server_deps):
    respx.post(ANTHROPIC_API).respond(json=_msg([], "refusal"))

    core = _core(settings, server_deps)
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
    responses = iter(
        [
            _msg([_tool_use()], "tool_use"),
            _msg(
                [{"type": "text", "text": "I couldn't find that page. <sources>[]</sources>"}],
                "end_turn",
            ),
        ]
    )
    respx.post(ANTHROPIC_API).mock(
        side_effect=lambda request: httpx.Response(200, json=next(responses))
    )

    core = _core(settings, server_deps)
    try:
        answer = await core.ask("Tell me about Nonexistent Page")
    finally:
        await core.aclose()

    assert answer.trace.tool_calls[0].is_error
    assert "couldn't find" in answer.text
    assert answer.trace.error is None  # tool failure degrades the run, never crashes it
