"""Anthropic adapter: a 1:1 port of the original AgentCore._llm_call.

History entries are exactly what the pre-seam code kept: plain user dicts,
{"role": "assistant", "content": <raw SDK content-block list>} (unchanged
passthrough — required so adaptive-thinking blocks and their signatures
round-trip), and one user message per round carrying the tool_result blocks.
"""

from __future__ import annotations

from typing import Any

from anthropic import AsyncAnthropic

from gw2mcp.agent.types import LLMResponse, ToolCall, ToolResult, Usage
from gw2mcp.common.settings import Settings


class AnthropicProvider:
    def __init__(self, settings: Settings, client: AsyncAnthropic | None = None) -> None:
        self._settings = settings
        self._client = client or AsyncAnthropic(api_key=settings.anthropic_api_key or None)

    def user_message(self, text: str) -> Any:
        return {"role": "user", "content": text}

    def assistant_message(self, text: str) -> Any:
        return {"role": "assistant", "content": text}

    def tool_result_messages(self, results: list[ToolResult]) -> list[Any]:
        return [
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": r.call_id,
                        "content": r.content,
                        "is_error": r.is_error,
                    }
                    for r in results
                ],
            }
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
            "max_tokens": s.max_tokens,
            "system": system_prompt,
            "tools": tools,  # MCP schemas already match Anthropic's shape
            "messages": history,
        }
        if s.thinking == "adaptive":
            kwargs["thinking"] = {"type": "adaptive"}
        if s.effort:
            kwargs["output_config"] = {"effort": s.effort}
        if tool_choice_none:
            kwargs["tool_choice"] = {"type": "none"}

        resp = await self._client.messages.create(**kwargs)

        tool_calls = [
            ToolCall(id=b.id, name=b.name, arguments=dict(b.input or {}))
            for b in resp.content
            if b.type == "tool_use"
        ]
        if resp.stop_reason == "refusal":
            stop_reason = "refusal"
        elif tool_calls:
            stop_reason = "tool_use"
        else:
            stop_reason = "end_turn"
        return LLMResponse(
            stop_reason=stop_reason,
            text="".join(b.text for b in resp.content if b.type == "text"),
            tool_calls=tool_calls,
            usage=Usage(resp.usage.input_tokens, resp.usage.output_tokens),
            raw_message={"role": "assistant", "content": resp.content},
        )
