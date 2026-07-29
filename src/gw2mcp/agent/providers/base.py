"""LLM provider seam (spec §6.1): the Protocol AgentCore's loop programs
against, plus the settings-driven factory that selects a concrete adapter
(mirrors mcp_client.build_client_factory's transport-selection pattern).

AgentCore never inspects a history entry's internals — it only ever appends
what a provider handed back (LLMResponse.raw_message) or built
(user_message / tool_result_messages) and passes the accumulated list to that
same provider's next send() call. That opacity is what lets Anthropic's
adaptive-thinking blocks (and any future provider-side reasoning state)
round-trip correctly without AgentCore or toolcall.py knowing they exist.
"""

from __future__ import annotations

from typing import Any, Protocol

from gw2mcp.agent.types import LLMResponse, ToolResult
from gw2mcp.common.settings import Settings


class LLMProvider(Protocol):
    def user_message(self, text: str) -> Any:
        """Build a plain user turn in this provider's native history shape."""
        ...

    def assistant_message(self, text: str) -> Any:
        """Build a plain-text assistant turn (used to replay prior-session
        answers; no tool blocks, no thinking state)."""
        ...

    def tool_result_messages(self, results: list[ToolResult]) -> list[Any]:
        """Build the history entries for one round's tool outputs."""
        ...

    async def send(
        self,
        history: list[Any],
        tools: list[dict],
        *,
        system_prompt: str,
        tool_choice_none: bool = False,
    ) -> LLMResponse:
        """One LLM call. tools is the neutral {name, description, input_schema}
        list from AgentMcpClient.list_tool_schemas(); each provider does its
        own wire translation. Deadline enforcement is the caller's job
        (AgentCore wraps this in asyncio.wait_for)."""
        ...


def build_provider(settings: Settings) -> LLMProvider:
    if settings.llm_provider == "anthropic":
        from gw2mcp.agent.providers.anthropic_provider import AnthropicProvider

        return AnthropicProvider(settings)
    if settings.llm_provider == "openai":
        from gw2mcp.agent.providers.openai_compat import OpenAIProvider

        return OpenAIProvider(settings)
    if settings.llm_provider == "openrouter":
        from gw2mcp.agent.providers.openai_compat import OpenRouterProvider

        return OpenRouterProvider(settings)
    raise ValueError(f"unknown LLM_PROVIDER: {settings.llm_provider!r}")
