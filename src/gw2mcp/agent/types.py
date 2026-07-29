"""Structured results of an agent run, plus the provider-neutral LLM shapes
the loop programs against (spec §6.1)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

REFUSAL_TEXT = "Sorry — I can't help with that request."


@dataclass
class Citation:
    title: str
    url: str


@dataclass
class ToolCallRecord:
    name: str
    args: dict
    duration_ms: int
    is_error: bool = False


@dataclass
class LLMCallRecord:
    input_tokens: int
    output_tokens: int
    duration_ms: int


@dataclass
class UserContext:
    """Who asked. Phase 2 fills user/guild ids; person_id is the unified-
    identity id resolved by the admission gate. Like user/guild ids it is
    injected at the tool layer and never enters LLM context (spec §7)."""

    user_id: str | None = None
    guild_id: str | None = None
    person_id: str | None = None


@dataclass(frozen=True)
class Progress:
    """One research-status snapshot, emitted per tool round before the tools
    run. Surface-agnostic: adapters own all rendering (spec
    2026-07-24-discord-progress-edits)."""

    round_no: int  # 1-based round that just requested tools
    max_rounds: int
    tool_calls: list[tuple[str, dict]]  # (name, loggable args) per call
    pages_read: int


StopReason = Literal["tool_use", "end_turn", "refusal"]


@dataclass
class ToolCall:
    """One tool invocation requested by the model, provider-neutral."""

    id: str
    name: str
    arguments: dict


@dataclass
class ToolResult:
    """The outcome of one ToolCall, ready for the provider to encode."""

    call_id: str
    name: str
    content: str
    is_error: bool = False


@dataclass
class Usage:
    input_tokens: int
    output_tokens: int


@dataclass
class LLMResponse:
    """One LLM turn, normalized. Every field is inspected by AgentCore's loop
    except raw_message, which is opaque provider-native state appended straight
    back into history — that opacity is what lets Anthropic thinking blocks
    (and any future provider-side reasoning state) round-trip untouched."""

    stop_reason: StopReason
    text: str
    tool_calls: list[ToolCall]
    usage: Usage
    raw_message: Any


@dataclass
class RunTrace:
    question: str
    model_id: str
    provider: str = "anthropic"
    run_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    llm_calls: list[LLMCallRecord] = field(default_factory=list)
    rounds_used: int = 0
    cost_usd: float | None = None
    latency_ms: int = 0
    timed_out: bool = False
    hit_round_cap: bool = False
    error: str | None = None
    user_id: str | None = None
    guild_id: str | None = None
    person_id: str | None = None

    @property
    def input_tokens(self) -> int:
        return sum(c.input_tokens for c in self.llm_calls)

    @property
    def output_tokens(self) -> int:
        return sum(c.output_tokens for c in self.llm_calls)


@dataclass
class Answer:
    text: str
    citations: list[Citation]
    trace: RunTrace

    @property
    def is_clean(self) -> bool:
        """Safe to store in a conversation session: the run completed without
        error or timeout and the model didn't refuse."""
        return (
            self.trace.error is None
            and not self.trace.timed_out
            and self.text != REFUSAL_TEXT
            and bool(self.text.strip())
        )
