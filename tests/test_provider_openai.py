"""OpenAI wire-format contract: Chat Completions request shape, response
normalization (tool_calls with JSON-string arguments, refusal field, usage
field names), and the native-history round-trip."""

import json

import httpx
import pytest
import respx
from openai import AsyncOpenAI

from conftest import TOOL_SCHEMAS, oai_completion as _completion

from gw2mcp.agent.providers.openai_compat import OpenAIProvider
from gw2mcp.agent.types import ToolResult

OPENAI_API = "https://api.openai.com/v1/chat/completions"


def _tool_call_msg() -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "wiki_get_page", "arguments": '{"title": "Skyscale"}'},
            }
        ],
    }


@pytest.fixture
def openai_settings(settings):
    return settings.model_copy(
        update={"llm_provider": "openai", "model_id": "gpt-5.6-terra", "openai_api_key": "test"}
    )


def _provider(openai_settings) -> OpenAIProvider:
    return OpenAIProvider(openai_settings, client=AsyncOpenAI(api_key="test-key"))


@respx.mock
async def test_request_shape_and_normalization(openai_settings):
    route = respx.post(OPENAI_API).respond(json=_completion(_tool_call_msg(), "tool_calls"))
    provider = _provider(openai_settings)

    resp = await provider.send(
        [provider.user_message("q")], TOOL_SCHEMAS, system_prompt="SYS"
    )

    body = json.loads(route.calls.last.request.content)
    assert body["messages"][0] == {"role": "system", "content": "SYS"}
    assert body["max_completion_tokens"] == openai_settings.max_tokens
    assert body["tools"][0]["type"] == "function"
    assert body["tools"][0]["function"]["name"] == "wiki_get_page"
    assert body["tools"][0]["function"]["parameters"]["properties"]["title"] == {
        "type": "string"
    }
    assert "thinking" not in body  # Anthropic-only knob never leaks here
    assert "reasoning_effort" not in body  # effort unset

    assert resp.stop_reason == "tool_use"
    # JSON-string arguments arrive parsed into a dict.
    assert resp.tool_calls[0].arguments == {"title": "Skyscale"}
    assert resp.tool_calls[0].id == "call_1"
    assert resp.usage.input_tokens == 1000 and resp.usage.output_tokens == 200


@respx.mock
async def test_effort_maps_to_reasoning_effort_with_clamp(openai_settings):
    route = respx.post(OPENAI_API).respond(
        json=_completion({"role": "assistant", "content": "hi"}, "stop")
    )
    provider = _provider(openai_settings.model_copy(update={"effort": "xhigh"}))

    await provider.send([provider.user_message("q")], TOOL_SCHEMAS, system_prompt="SYS")

    body = json.loads(route.calls.last.request.content)
    assert body["reasoning_effort"] == "high"  # xhigh exceeds OpenAI's scale


@respx.mock
async def test_tool_choice_none_is_bare_string(openai_settings):
    route = respx.post(OPENAI_API).respond(
        json=_completion({"role": "assistant", "content": "done"}, "stop")
    )
    provider = _provider(openai_settings)

    resp = await provider.send(
        [provider.user_message("q")], TOOL_SCHEMAS, system_prompt="SYS", tool_choice_none=True
    )

    body = json.loads(route.calls.last.request.content)
    assert body["tool_choice"] == "none"
    assert resp.stop_reason == "end_turn"
    assert resp.text == "done"


@respx.mock
async def test_refusal_field_maps_to_refusal_stop_reason(openai_settings):
    respx.post(OPENAI_API).respond(
        json=_completion(
            {"role": "assistant", "content": None, "refusal": "I can't help with that."},
            "stop",
        )
    )
    resp = await _provider(openai_settings).send(
        [{"role": "user", "content": "q"}], TOOL_SCHEMAS, system_prompt="SYS"
    )
    assert resp.stop_reason == "refusal"


@respx.mock
async def test_native_history_round_trip(openai_settings):
    responses = iter(
        [
            _completion(_tool_call_msg(), "tool_calls"),
            _completion({"role": "assistant", "content": "answer"}, "stop"),
        ]
    )
    route = respx.post(OPENAI_API).mock(
        side_effect=lambda request: httpx.Response(200, json=next(responses))
    )
    provider = _provider(openai_settings)

    history = [provider.user_message("q")]
    first = await provider.send(history, TOOL_SCHEMAS, system_prompt="SYS")
    history.append(first.raw_message)
    history.extend(
        provider.tool_result_messages(
            [ToolResult(call_id="call_1", name="wiki_get_page", content='{"ok": 1}')]
        )
    )
    second = await provider.send(history, TOOL_SCHEMAS, system_prompt="SYS")

    body = json.loads(route.calls.last.request.content)
    # The assistant turn round-trips with its tool_calls (arguments still a
    # JSON string, exactly as the API returned them)...
    assistant = body["messages"][2]
    assert assistant["role"] == "assistant"
    assert assistant["tool_calls"][0]["id"] == "call_1"
    assert assistant["tool_calls"][0]["function"]["arguments"] == '{"title": "Skyscale"}'
    # ...and each tool output is its own role:"tool" message.
    assert body["messages"][3] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": '{"ok": 1}',
    }
    assert second.text == "answer"


def test_assistant_message_is_plain_text_turn(settings):
    provider = OpenAIProvider(settings, client=object())
    assert provider.assistant_message("prior answer") == {
        "role": "assistant",
        "content": "prior answer",
    }
