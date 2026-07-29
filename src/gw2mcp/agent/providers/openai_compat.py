"""OpenAI-compatible adapters: OpenAI and OpenRouter share one wire format
(Chat Completions via the openai SDK); they differ only in client construction
and the reasoning-knob shape, so each subclass overrides exactly those two.

History entries are OpenAI-native: plain user dicts, the assistant message as
returned by the API (model_dump, preserving tool_calls with their JSON-string
arguments verbatim), and one {"role": "tool"} message per tool result.
"""

from __future__ import annotations

import json
from typing import Any

from openai import AsyncOpenAI

from gw2mcp.agent.types import LLMResponse, ToolCall, ToolResult, Usage
from gw2mcp.common.settings import Settings

# settings.effort allows Anthropic's full scale; OpenAI-compatible scales stop
# at high, so the two top tiers clamp down rather than erroring the request.
_EFFORT_CLAMP = {"xhigh": "high", "max": "high"}


class OpenAICompatProvider:
    def __init__(self, settings: Settings, client: AsyncOpenAI | None = None) -> None:
        self._settings = settings
        self._client = client or self._make_client(settings)

    def _make_client(self, settings: Settings) -> AsyncOpenAI:
        raise NotImplementedError

    def _reasoning_kwargs(self, effort: str) -> dict:
        raise NotImplementedError

    def user_message(self, text: str) -> Any:
        return {"role": "user", "content": text}

    def assistant_message(self, text: str) -> Any:
        return {"role": "assistant", "content": text}

    def tool_result_messages(self, results: list[ToolResult]) -> list[Any]:
        # No is_error flag on the wire; failures are already encoded in the
        # content as {"error": ...} JSON by AgentToolExecutor.
        return [
            {"role": "tool", "tool_call_id": r.call_id, "content": r.content}
            for r in results
        ]

    async def send(
        self,
        history: list[Any],
        tools: list[dict],
        *,
        system_prompt: str,
        tool_choice_none: bool = False,
    ) -> LLMResponse:
        s = self._settings
        kwargs: dict = {
            "model": s.model_id,
            "max_completion_tokens": s.max_tokens,
            "messages": [{"role": "system", "content": system_prompt}, *history],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t["input_schema"],
                    },
                }
                for t in tools
            ],
        }
        if tool_choice_none:
            kwargs["tool_choice"] = "none"
        if s.effort:
            kwargs.update(self._reasoning_kwargs(_EFFORT_CLAMP.get(s.effort, s.effort)))

        resp = await self._client.chat.completions.create(**kwargs)

        msg = resp.choices[0].message
        tool_calls = []
        for tc in msg.tool_calls or []:
            try:
                arguments = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                arguments = {}
            tool_calls.append(ToolCall(id=tc.id, name=tc.function.name, arguments=arguments))
        if getattr(msg, "refusal", None):
            stop_reason = "refusal"
        elif tool_calls:
            stop_reason = "tool_use"
        else:
            stop_reason = "end_turn"
        usage = resp.usage
        return LLMResponse(
            stop_reason=stop_reason,
            text=msg.content or "",
            tool_calls=tool_calls,
            usage=Usage(
                usage.prompt_tokens if usage else 0,
                usage.completion_tokens if usage else 0,
            ),
            # The SDK's own serialization, so whatever the API returned
            # (tool_calls, provider-side reasoning fields) round-trips exactly.
            raw_message=msg.model_dump(exclude_none=True),
        )


class OpenAIProvider(OpenAICompatProvider):
    def _make_client(self, settings: Settings) -> AsyncOpenAI:
        return AsyncOpenAI(api_key=settings.openai_api_key or None)

    def _reasoning_kwargs(self, effort: str) -> dict:
        return {"reasoning_effort": effort}


class OpenRouterProvider(OpenAICompatProvider):
    def _make_client(self, settings: Settings) -> AsyncOpenAI:
        return AsyncOpenAI(
            api_key=settings.openrouter_api_key or None,
            base_url="https://openrouter.ai/api/v1",
        )

    def _reasoning_kwargs(self, effort: str) -> dict:
        # OpenRouter's reasoning param is not in the openai SDK's signature.
        # enabled:true is explicit because hybrid-thinking models (DeepSeek v4)
        # default to non-think and OpenRouter's docs don't promise that effort
        # alone enables thinking.
        return {"extra_body": {"reasoning": {"enabled": True, "effort": effort}}}
