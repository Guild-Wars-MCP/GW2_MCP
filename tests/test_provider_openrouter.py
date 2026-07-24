"""OpenRouter contract: same Chat Completions wire format as OpenAI (shared
base class), differing only in base_url and the reasoning-knob shape."""

import json

import pytest
import respx
from openai import AsyncOpenAI

from conftest import TOOL_SCHEMAS, oai_completion as _completion

from gw2mcp.agent.providers.openai_compat import OpenRouterProvider
from gw2mcp.agent.types import ToolResult

OPENROUTER_API = "https://openrouter.ai/api/v1/chat/completions"


@pytest.fixture
def openrouter_settings(settings):
    return settings.model_copy(
        update={
            "llm_provider": "openrouter",
            "model_id": "anthropic/claude-sonnet-5",
            "openrouter_api_key": "test",
        }
    )


def test_default_client_points_at_openrouter(openrouter_settings):
    provider = OpenRouterProvider(openrouter_settings)
    assert str(provider._client.base_url).startswith("https://openrouter.ai/api/v1")


@respx.mock
async def test_effort_maps_to_reasoning_object_with_clamp(openrouter_settings):
    route = respx.post(OPENROUTER_API).respond(
        json=_completion({"role": "assistant", "content": "hi"}, "stop")
    )
    provider = OpenRouterProvider(
        openrouter_settings.model_copy(update={"effort": "max"}),
        client=AsyncOpenAI(api_key="test-key", base_url="https://openrouter.ai/api/v1"),
    )

    resp = await provider.send(
        [provider.user_message("q")], TOOL_SCHEMAS, system_prompt="SYS"
    )

    body = json.loads(route.calls.last.request.content)
    # OpenRouter's knob is an object (via extra_body), not OpenAI's bare string.
    # enabled:true is explicit because hybrid-thinking models (DeepSeek v4)
    # default to non-think and the docs don't promise effort alone enables it.
    assert body["reasoning"] == {"enabled": True, "effort": "high"}  # max clamps to high
    assert "reasoning_effort" not in body
    assert body["model"] == "anthropic/claude-sonnet-5"
    assert resp.text == "hi"
    assert resp.usage.input_tokens == 1000


@respx.mock
async def test_reasoning_details_round_trip_across_tool_call_turn(openrouter_settings):
    """DeepSeek thinking mode requires each assistant turn's reasoning fields
    to be passed back verbatim on the next request after a tool call —
    dropping them breaks the turn (OpenRouter contract). raw_message must
    therefore preserve the SDK's extra (non-OpenAI) response fields."""
    reasoning_details = [
        {
            "type": "reasoning.text",
            "text": "The user wants event times; call get_event_timer.",
            "format": "deepseek-v4",
            "index": 0,
        }
    ]
    tool_call_msg = {
        "role": "assistant",
        "content": None,
        "reasoning": "The user wants event times; call get_event_timer.",
        "reasoning_details": reasoning_details,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "get_event_timer",
                    "arguments": '{"query": "ley-line anomaly", "count": 3}',
                },
            }
        ],
    }
    route = respx.post(OPENROUTER_API)
    route.side_effect = [
        respx.MockResponse(200, json=_completion(tool_call_msg, "tool_calls")),
        respx.MockResponse(
            200, json=_completion({"role": "assistant", "content": "done"}, "stop")
        ),
    ]
    provider = OpenRouterProvider(
        openrouter_settings,
        client=AsyncOpenAI(api_key="test-key", base_url="https://openrouter.ai/api/v1"),
    )

    history = [provider.user_message("when is the next ley-line anomaly")]
    resp = await provider.send(history, TOOL_SCHEMAS, system_prompt="SYS")
    assert resp.stop_reason == "tool_use"
    assert resp.tool_calls[0].arguments == {"query": "ley-line anomaly", "count": 3}

    # Exactly what AgentCore.ask does between rounds.
    history.append(resp.raw_message)
    history.extend(
        provider.tool_result_messages(
            [ToolResult(call_id="call_1", name="get_event_timer", content="{}", is_error=False)]
        )
    )
    await provider.send(history, TOOL_SCHEMAS, system_prompt="SYS")

    body = json.loads(route.calls.last.request.content)
    assistant = body["messages"][2]  # [system, user, assistant, tool]
    assert assistant["reasoning_details"] == reasoning_details
    assert assistant["reasoning"] == "The user wants event times; call get_event_timer."
    # tool_calls arguments must go back as the verbatim JSON string.
    assert assistant["tool_calls"][0]["function"]["arguments"] == (
        '{"query": "ley-line anomaly", "count": 3}'
    )
    assert body["messages"][3] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": "{}",
    }
