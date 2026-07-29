"""Anthropic wire-format contract: request kwargs, response normalization, and
the native-history round-trip, mocked at the HTTP layer like the pre-seam
agent tests were."""

import json

import httpx
import respx
from anthropic import AsyncAnthropic

from conftest import TOOL_SCHEMAS

from gw2mcp.agent.providers.anthropic_provider import AnthropicProvider
from gw2mcp.agent.types import ToolResult

ANTHROPIC_API = "https://api.anthropic.com/v1/messages"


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


def _provider(settings) -> AnthropicProvider:
    return AnthropicProvider(settings, client=AsyncAnthropic(api_key="test-key"))


@respx.mock
async def test_request_shape_and_normalization(settings):
    route = respx.post(ANTHROPIC_API).respond(json=_msg([_tool_use()], "tool_use"))
    provider = _provider(settings.model_copy(update={"effort": "xhigh"}))

    resp = await provider.send(
        [provider.user_message("q")], TOOL_SCHEMAS, system_prompt="SYS"
    )

    body = json.loads(route.calls.last.request.content)
    assert body["system"] == "SYS"
    assert body["model"] == settings.model_id
    assert body["tools"][0]["input_schema"]["properties"]["title"] == {"type": "string"}
    assert body["thinking"] == {"type": "adaptive"}  # settings default
    assert body["output_config"] == {"effort": "xhigh"}  # no clamp on Anthropic
    assert "tool_choice" not in body

    assert resp.stop_reason == "tool_use"
    assert resp.tool_calls[0].name == "wiki_get_page"
    assert resp.tool_calls[0].arguments == {"title": "Skyscale"}
    assert resp.usage.input_tokens == 1000 and resp.usage.output_tokens == 200


@respx.mock
async def test_tool_choice_none_and_thinking_off(settings):
    route = respx.post(ANTHROPIC_API).respond(
        json=_msg([{"type": "text", "text": "done"}], "end_turn")
    )
    provider = _provider(settings.model_copy(update={"thinking": "off"}))

    resp = await provider.send(
        [provider.user_message("q")], TOOL_SCHEMAS, system_prompt="SYS", tool_choice_none=True
    )

    body = json.loads(route.calls.last.request.content)
    assert body["tool_choice"] == {"type": "none"}
    assert "thinking" not in body
    assert resp.stop_reason == "end_turn"
    assert resp.text == "done"


@respx.mock
async def test_refusal_maps_to_refusal_stop_reason(settings):
    respx.post(ANTHROPIC_API).respond(json=_msg([], "refusal"))
    resp = await _provider(settings).send(
        [{"role": "user", "content": "q"}], TOOL_SCHEMAS, system_prompt="SYS"
    )
    assert resp.stop_reason == "refusal"


@respx.mock
async def test_native_history_round_trip(settings):
    responses = iter(
        [
            _msg([_tool_use()], "tool_use"),
            _msg([{"type": "text", "text": "answer"}], "end_turn"),
        ]
    )
    route = respx.post(ANTHROPIC_API).mock(
        side_effect=lambda request: httpx.Response(200, json=next(responses))
    )
    provider = _provider(settings)

    history = [provider.user_message("q")]
    first = await provider.send(history, TOOL_SCHEMAS, system_prompt="SYS")
    history.append(first.raw_message)
    history.extend(
        provider.tool_result_messages(
            [ToolResult(call_id="tu_1", name="wiki_get_page", content='{"ok": 1}')]
        )
    )
    second = await provider.send(history, TOOL_SCHEMAS, system_prompt="SYS")

    body = json.loads(route.calls.last.request.content)
    # The assistant turn carries the SDK content blocks back verbatim...
    assert body["messages"][1]["role"] == "assistant"
    assert body["messages"][1]["content"][0]["type"] == "tool_use"
    assert body["messages"][1]["content"][0]["id"] == "tu_1"
    # ...and the tool outputs ride one user message of tool_result blocks.
    assert body["messages"][2]["role"] == "user"
    assert body["messages"][2]["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "tu_1",
        "content": '{"ok": 1}',
        "is_error": False,
    }
    assert second.text == "answer"


def test_assistant_message_is_plain_text_turn(settings):
    provider = AnthropicProvider(settings, client=object())
    assert provider.assistant_message("prior answer") == {
        "role": "assistant",
        "content": "prior answer",
    }
