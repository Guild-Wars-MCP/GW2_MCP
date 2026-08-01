# Discord Conversation Session Memory Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `/gw2` follow-up questions work by replaying the last few question/answer text pairs per Discord user into the agent's history.

**Architecture:** An in-memory `ConversationStore` (Q/A text pairs, TTL + turn cap) owned by the Discord adapter; a new `assistant_message` method on the `LLMProvider` seam; a stateless `prior_turns` parameter on `AgentCore.ask` that seeds history with plain user/assistant turns; a `/reset` command. Spec: `docs/superpowers/specs/2026-07-29-discord-session-memory-design.md`.

**Tech Stack:** Python 3.11+, discord.py app commands, pytest (`asyncio_mode = "auto"` — async tests need no marker), ruff.

## Global Constraints

- No new dependencies. No DB migrations, no `RunTrace` schema changes.
- Session state is in-memory only; store only `(question, answer_text)` string pairs — never provider-native history objects.
- Settings defaults (exact): `conversation_ttl_s: float = 1800.0`, `conversation_max_turns: int = 5`, `conversation_answer_max_chars: int = 4000`. Sweep threshold: module constant `SWEEP_THRESHOLD = 1000`.
- New Discord command is named `reset` (plain name, matching `/about`, `/link` — NOT `gw2reset`).
- Refusal sentinel text (exact, em dash): `"Sorry — I can't help with that request."`
- Run a task's tests with `pytest tests/<file> -v`; before every commit also run `ruff check .` (must pass).
- All files use `from __future__ import annotations`; match surrounding style.

---

### Task 1: ConversationStore + settings

**Files:**
- Create: `src/gw2mcp/agent/conversation.py`
- Create: `tests/test_conversation.py`
- Modify: `src/gw2mcp/common/settings.py` (Discord section, after `discord_db_pool_size: int = 5`, ~line 81)

**Interfaces:**
- Consumes: nothing new.
- Produces (later tasks rely on these exact names):
  - `QAPair(question: str, answer: str)` — NamedTuple
  - `ConversationStore(*, ttl_s: float, max_turns: int, answer_max_chars: int, clock: Callable[[], float] = time.monotonic)`
  - `ConversationStore.get(key: str) -> list[QAPair]`
  - `ConversationStore.append(key: str, question: str, answer: str) -> None`
  - `ConversationStore.reset(key: str) -> None`
  - `SWEEP_THRESHOLD = 1000` (module constant)
  - Settings fields `conversation_ttl_s`, `conversation_max_turns`, `conversation_answer_max_chars`

- [ ] **Step 1: Write the failing tests**

Create `tests/test_conversation.py`:

```python
"""ConversationStore unit tests (spec: 2026-07-29-discord-session-memory-design)."""

from __future__ import annotations

from gw2mcp.agent.conversation import SWEEP_THRESHOLD, ConversationStore, QAPair


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _store(clock, ttl_s=1800.0, max_turns=5, answer_max_chars=4000) -> ConversationStore:
    return ConversationStore(
        ttl_s=ttl_s, max_turns=max_turns, answer_max_chars=answer_max_chars, clock=clock
    )


def test_get_unknown_key_returns_empty():
    assert _store(FakeClock()).get("u1:g1") == []


def test_append_then_get_roundtrips():
    store = _store(FakeClock())
    store.append("u1:g1", "q1", "a1")
    assert store.get("u1:g1") == [QAPair("q1", "a1")]


def test_ttl_measured_from_last_activity():
    clock = FakeClock()
    store = _store(clock)
    store.append("u1:g1", "q1", "a1")
    clock.now += 1700
    store.append("u1:g1", "q2", "a2")  # extends the session
    clock.now += 1700
    assert len(store.get("u1:g1")) == 2  # 1700s since last activity: alive
    clock.now += 1801
    assert store.get("u1:g1") == []  # past TTL: gone


def test_expired_session_starts_fresh_on_append():
    clock = FakeClock()
    store = _store(clock)
    store.append("u1:g1", "q1", "a1")
    clock.now += 1801
    store.append("u1:g1", "q2", "a2")
    assert store.get("u1:g1") == [QAPair("q2", "a2")]


def test_turn_cap_drops_oldest():
    store = _store(FakeClock(), max_turns=2)
    store.append("k", "q1", "a1")
    store.append("k", "q2", "a2")
    store.append("k", "q3", "a3")
    assert store.get("k") == [QAPair("q2", "a2"), QAPair("q3", "a3")]


def test_answer_truncated_to_max_chars():
    store = _store(FakeClock(), answer_max_chars=10)
    store.append("k", "q", "x" * 50)
    assert store.get("k") == [QAPair("q", "x" * 10)]


def test_reset_clears_and_is_idempotent():
    store = _store(FakeClock())
    store.append("k", "q", "a")
    store.reset("k")
    assert store.get("k") == []
    store.reset("k")  # missing key: no error


def test_sweep_evicts_expired_sessions_when_store_grows():
    clock = FakeClock()
    store = _store(clock)
    for i in range(SWEEP_THRESHOLD):
        store.append(f"old{i}", "q", "a")
    clock.now += 1801
    store.append("new", "q", "a")  # crosses threshold -> sweep
    assert store.get("new") == [QAPair("q", "a")]
    assert store.get("old0") == []


def test_settings_defaults(settings):
    assert settings.conversation_ttl_s == 1800.0
    assert settings.conversation_max_turns == 5
    assert settings.conversation_answer_max_chars == 4000
```

(`settings` is the existing fixture in `tests/conftest.py`.)

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_conversation.py -v`
Expected: FAIL/ERROR with `ModuleNotFoundError: No module named 'gw2mcp.agent.conversation'` (and the settings test fails on missing attributes).

- [ ] **Step 3: Implement**

Create `src/gw2mcp/agent/conversation.py`:

```python
"""In-memory per-user conversation sessions for /gw2 follow-up questions.

Stores only (question, answer_text) string pairs — never provider-native
history objects — so sessions are provider-neutral, tiny, and survive an
LLM_PROVIDER switch (spec: 2026-07-29-discord-session-memory-design).
"""

from __future__ import annotations

import time
from collections import deque
from typing import Callable, NamedTuple

SWEEP_THRESHOLD = 1000


class QAPair(NamedTuple):
    question: str
    answer: str


class _Session:
    __slots__ = ("turns", "last_active")

    def __init__(self, max_turns: int, now: float) -> None:
        self.turns: deque[QAPair] = deque(maxlen=max_turns)
        self.last_active = now


class ConversationStore:
    def __init__(
        self,
        *,
        ttl_s: float,
        max_turns: int,
        answer_max_chars: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_s = ttl_s
        self._max_turns = max_turns
        self._answer_max_chars = answer_max_chars
        self._clock = clock
        self._sessions: dict[str, _Session] = {}

    def get(self, key: str) -> list[QAPair]:
        session = self._sessions.get(key)
        if session is None:
            return []
        if self._clock() - session.last_active > self._ttl_s:
            del self._sessions[key]
            return []
        return list(session.turns)

    def append(self, key: str, question: str, answer: str) -> None:
        now = self._clock()
        session = self._sessions.get(key)
        if session is None or now - session.last_active > self._ttl_s:
            session = _Session(self._max_turns, now)
            self._sessions[key] = session
        session.turns.append(QAPair(question, answer[: self._answer_max_chars]))
        session.last_active = now
        if len(self._sessions) > SWEEP_THRESHOLD:
            self._sweep(now)

    def reset(self, key: str) -> None:
        self._sessions.pop(key, None)

    def _sweep(self, now: float) -> None:
        expired = [k for k, s in self._sessions.items() if now - s.last_active > self._ttl_s]
        for k in expired:
            del self._sessions[k]
```

In `src/gw2mcp/common/settings.py`, directly after `discord_db_pool_size: int = 5`, add:

```python
    # /gw2 conversation session memory (in-memory only; lost on restart)
    conversation_ttl_s: float = 1800.0
    conversation_max_turns: int = 5
    conversation_answer_max_chars: int = 4000
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_conversation.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
ruff check . && git add src/gw2mcp/agent/conversation.py src/gw2mcp/common/settings.py tests/test_conversation.py && git commit -m "feat: in-memory ConversationStore with TTL, turn cap, and sweep"
```

---

### Task 2: assistant_message on the provider seam

**Files:**
- Modify: `src/gw2mcp/agent/providers/base.py` (Protocol, after `user_message`, ~line 24)
- Modify: `src/gw2mcp/agent/providers/anthropic_provider.py` (after `user_message`, ~line 25)
- Modify: `src/gw2mcp/agent/providers/openai_compat.py` (class `OpenAICompatProvider`, after `user_message`, ~line 37)
- Modify: `tests/conftest.py` (class `FakeProvider`, after `user_message`, ~line 51)
- Test: `tests/test_provider_anthropic.py`, `tests/test_provider_openai.py`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces: `LLMProvider.assistant_message(text: str) -> Any` on the protocol and on `AnthropicProvider`, `OpenAICompatProvider` (inherited by `OpenAIProvider`/`OpenRouterProvider`), and the test `FakeProvider`. All return `{"role": "assistant", "content": text}`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_provider_anthropic.py` (it already imports `AnthropicProvider` and uses the `settings` fixture; extend imports only if missing):

```python
def test_assistant_message_is_plain_text_turn(settings):
    provider = AnthropicProvider(settings, client=object())
    assert provider.assistant_message("prior answer") == {
        "role": "assistant",
        "content": "prior answer",
    }
```

Append to `tests/test_provider_openai.py` (same import rule for `OpenAIProvider`):

```python
def test_assistant_message_is_plain_text_turn(settings):
    provider = OpenAIProvider(settings, client=object())
    assert provider.assistant_message("prior answer") == {
        "role": "assistant",
        "content": "prior answer",
    }
```

(`client=object()` skips real SDK client construction; `assistant_message` never touches the client.)

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_provider_anthropic.py tests/test_provider_openai.py -v -k assistant_message`
Expected: FAIL with `AttributeError: ... has no attribute 'assistant_message'`.

- [ ] **Step 3: Implement**

In `src/gw2mcp/agent/providers/base.py`, inside `class LLMProvider(Protocol)`, after `user_message`:

```python
    def assistant_message(self, text: str) -> Any:
        """Build a plain-text assistant turn (used to replay prior-session
        answers; no tool blocks, no thinking state)."""
        ...
```

In `src/gw2mcp/agent/providers/anthropic_provider.py`, after `user_message`:

```python
    def assistant_message(self, text: str) -> Any:
        return {"role": "assistant", "content": text}
```

In `src/gw2mcp/agent/providers/openai_compat.py`, in `OpenAICompatProvider` after `user_message`:

```python
    def assistant_message(self, text: str) -> Any:
        return {"role": "assistant", "content": text}
```

In `tests/conftest.py`, in `FakeProvider` after `user_message`:

```python
    def assistant_message(self, text: str):
        return {"role": "assistant", "content": text}
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_provider_anthropic.py tests/test_provider_openai.py tests/test_provider_openrouter.py -v`
Expected: all PASS (including pre-existing tests).

- [ ] **Step 5: Commit**

```bash
ruff check . && git add src/gw2mcp/agent/providers/base.py src/gw2mcp/agent/providers/anthropic_provider.py src/gw2mcp/agent/providers/openai_compat.py tests/conftest.py tests/test_provider_anthropic.py tests/test_provider_openai.py && git commit -m "feat: assistant_message on the LLM provider seam"
```

---

### Task 3: Answer.is_clean + prior_turns seeding in AgentCore

**Files:**
- Modify: `src/gw2mcp/agent/types.py` (module constant + `Answer` class, ~lines 127-130)
- Modify: `src/gw2mcp/agent/core.py` (imports ~lines 21-38, sentinel ~line 50, `ask()` ~lines 88-115)
- Test: `tests/test_agent_core.py`

**Interfaces:**
- Consumes: `FakeProvider.assistant_message` (Task 2).
- Produces:
  - `REFUSAL_TEXT: str` in `gw2mcp.agent.types` (moved from core's private `_REFUSAL_TEXT`; identical text)
  - `Answer.is_clean -> bool` property
  - `AgentCore.ask(question, user_context=None, *, prior_turns: Sequence[tuple[str, str]] | None = None, on_progress=None)` — `QAPair` from Task 1 satisfies the tuple element type structurally; core does NOT import `conversation.py`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_agent_core.py`. `FakeProvider`, `llm_text`, and the `_core` helper are already in scope at the top of the file; extend the existing `gw2mcp.agent.types` import with `Answer`, `RunTrace`, `REFUSAL_TEXT` (only those not already imported):

```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_agent_core.py -v -k "prior_turns or is_clean"`
Expected: FAIL — `ImportError` on `REFUSAL_TEXT`, then `TypeError: ask() got an unexpected keyword argument 'prior_turns'` / `AttributeError: 'Answer' object has no attribute 'is_clean'`.

- [ ] **Step 3: Implement**

In `src/gw2mcp/agent/types.py`, after the imports at module level:

```python
REFUSAL_TEXT = "Sorry — I can't help with that request."
```

Extend the `Answer` class (keep its existing decorator and fields unchanged; add the property below the fields):

```python
    @property
    def is_clean(self) -> bool:
        """Safe to store in a conversation session: the run completed without
        error or timeout and the model didn't refuse."""
        return (
            self.trace.error is None
            and not self.trace.timed_out
            and self.text != REFUSAL_TEXT
        )
```

In `src/gw2mcp/agent/core.py`:

1. Change `from typing import Any, Awaitable, Callable` to `from typing import Any, Awaitable, Callable, Sequence`.
2. Add `REFUSAL_TEXT` to the existing `from gw2mcp.agent.types import (...)` block (alphabetical: between `Progress` and `RunTrace`).
3. Delete the line `_REFUSAL_TEXT = "Sorry — I can't help with that request."` and replace both `_REFUSAL_TEXT` usages inside `ask()` with `REFUSAL_TEXT`. (Verified: no other file references `_REFUSAL_TEXT`.)
4. Change the `ask` signature to:

```python
    async def ask(
        self,
        question: str,
        user_context: UserContext | None = None,
        *,
        prior_turns: Sequence[tuple[str, str]] | None = None,
        on_progress: Callable[[Progress], Awaitable[None]] | None = None,
    ) -> Answer:
```

5. Replace the line `history: list[Any] = [self._provider.user_message(question)]` with:

```python
                history: list[Any] = []
                for prev_question, prev_answer in prior_turns or ():
                    history.append(self._provider.user_message(prev_question))
                    history.append(self._provider.assistant_message(prev_answer))
                history.append(self._provider.user_message(question))
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_agent_core.py -v`
Expected: all PASS (including all pre-existing tests — the no-prior-turns path must be behavior-identical).

- [ ] **Step 5: Commit**

```bash
ruff check . && git add src/gw2mcp/agent/types.py src/gw2mcp/agent/core.py tests/test_agent_core.py && git commit -m "feat: prior_turns history seeding and Answer.is_clean"
```

---

### Task 4: Discord adapter wiring — read, replay, append

**Files:**
- Modify: `src/gw2mcp/agent/adapters/discord_bot.py` (imports; `BotDeps` ~line 90; `handle_ask` ~lines 109-150; `GW2Bot.__init__` ~lines 234-254)
- Test: `tests/test_discord_bot.py`

**Interfaces:**
- Consumes: `ConversationStore`, `QAPair`, settings fields (Task 1); `AgentCore.ask(..., prior_turns=...)` and `Answer.is_clean` (Task 3).
- Produces: `BotDeps.conversations: ConversationStore` (required field); module function `_session_key(user_id: str, guild_id: str | None) -> str`; session key format `f"{user_id}:{guild_id or 'dm'}"`. Task 5 relies on all three.

- [ ] **Step 1: Write the failing tests**

In `tests/test_discord_bot.py`:

1. Add `from gw2mcp.agent.conversation import ConversationStore` to the imports.
2. Extend `_answer` and `FakeAgentCore` (replace the existing definitions with these — same behavior plus unclean-answer support and `prior_turns` recording):

```python
def _answer(
    text: str,
    citations: list[Citation] | None = None,
    *,
    error: str | None = None,
    timed_out: bool = False,
) -> Answer:
    return Answer(
        text=text,
        citations=citations or [],
        trace=RunTrace(question="q", model_id="test-model", error=error, timed_out=timed_out),
    )


class FakeAgentCore:
    def __init__(
        self,
        text: str = "The answer.",
        raises: bool = False,
        progress_events: list[Progress] | None = None,
        error: str | None = None,
        timed_out: bool = False,
    ) -> None:
        self._text = text
        self._raises = raises
        self._progress_events = progress_events or []
        self._error = error
        self._timed_out = timed_out
        self.contexts: list = []
        self.prior_turns_seen: list[list] = []
        self.on_progress = None
        self.concurrent = 0
        self.max_concurrent = 0

    async def ask(
        self, question, user_context=None, *, prior_turns=None, on_progress=None
    ) -> Answer:
        if self._raises:
            raise RuntimeError("boom")
        self.contexts.append(user_context)
        self.prior_turns_seen.append(list(prior_turns) if prior_turns is not None else [])
        self.on_progress = on_progress
        if on_progress is not None:
            for event in self._progress_events:
                await on_progress(event)
        self.concurrent += 1
        self.max_concurrent = max(self.max_concurrent, self.concurrent)
        await asyncio.sleep(0.01)
        self.concurrent -= 1
        return _answer(self._text, error=self._error, timed_out=self._timed_out)
```

3. Add a store helper next to `_deps`, and extend `_deps` with a `conversations` parameter:

```python
def _conv_store(settings) -> ConversationStore:
    return ConversationStore(
        ttl_s=settings.conversation_ttl_s,
        max_turns=settings.conversation_max_turns,
        answer_max_chars=settings.conversation_answer_max_chars,
    )


def _deps(
    settings, gate=None, agent=None, pool=None, client_factory=None, conversations=None
) -> BotDeps:
    return BotDeps(
        gate=gate or FakeGate(),
        pool=pool or FakePoolHandle(),
        agent=agent or FakeAgentCore(),
        settings=settings,
        client_factory=client_factory or _http_client_factory(),
        conversations=conversations or _conv_store(settings),
    )
```

4. Add the new tests:

```python
async def test_followup_passes_prior_turns(settings):
    agent = FakeAgentCore(text="First answer.")
    deps = _deps(settings, agent=agent)
    await handle_ask(FakeInteraction(), "first question", deps)
    await handle_ask(FakeInteraction(), "follow-up", deps)
    assert agent.prior_turns_seen[0] == []
    assert agent.prior_turns_seen[1] == [("first question", "First answer.")]


async def test_dm_and_guild_sessions_are_separate(settings):
    agent = FakeAgentCore()
    deps = _deps(settings, agent=agent)
    await handle_ask(FakeInteraction(), "guild question", deps)
    await handle_ask(FakeInteraction(guild_id=None), "dm question", deps)
    assert agent.prior_turns_seen[1] == []  # DM never sees the guild session


async def test_unclean_answer_not_stored(settings):
    agent = FakeAgentCore(text="partial", timed_out=True)
    deps = _deps(settings, agent=agent)
    await handle_ask(FakeInteraction(), "q1", deps)
    await handle_ask(FakeInteraction(), "q2", deps)
    assert agent.prior_turns_seen[1] == []


async def test_gate_denial_leaves_session_untouched(settings):
    store = _conv_store(settings)
    agent = FakeAgentCore()
    await handle_ask(
        FakeInteraction(), "q1", _deps(settings, agent=agent, conversations=store)
    )
    denied = _deps(
        settings,
        gate=FakeGate(verdict=Verdict.BUDGET_EXCEEDED),
        agent=agent,
        conversations=store,
    )
    await handle_ask(FakeInteraction(), "q2", denied)
    assert len(agent.prior_turns_seen) == 1  # agent never called on denial
    assert store.get("12345:67890") == [("q1", "The answer.")]


async def test_raising_store_append_does_not_break_answer(settings):
    class BoomStore(ConversationStore):
        def append(self, key, question, answer):
            raise RuntimeError("boom")

    deps = _deps(
        settings,
        conversations=BoomStore(ttl_s=1800.0, max_turns=5, answer_max_chars=4000),
    )
    inter = FakeInteraction()
    await handle_ask(inter, "q", deps)
    assert any("The answer." in e for e in inter.edits)
    assert ERROR_TEXT not in inter.edits
```

(`FakeInteraction` defaults: user id `12345`, guild id `67890` — hence the `"12345:67890"` key. `Verdict`, `ERROR_TEXT` are already imported.)

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_discord_bot.py -v`
Expected: the new tests ERROR with `TypeError: BotDeps.__init__() got an unexpected keyword argument 'conversations'`; pre-existing tests may fail the same way via `_deps`. Nothing should fail for any other reason.

- [ ] **Step 3: Implement**

In `src/gw2mcp/agent/adapters/discord_bot.py`:

1. Add import: `from gw2mcp.agent.conversation import ConversationStore`.
2. In `BotDeps`, add a required field after `client_factory` and BEFORE the defaulted `user_locks` field:

```python
    conversations: ConversationStore
```

3. Add a module-level helper above `handle_ask`:

```python
def _session_key(user_id: str, guild_id: str | None) -> str:
    return f"{user_id}:{guild_id or 'dm'}"
```

4. In `handle_ask`, inside the `async with deps.user_locks[user_id]:` block, replace from the `answer = await deps.agent.ask(` call through the `await ledger.settle(...)` call with:

```python
            key = _session_key(user_id, guild_id)
            prior = deps.conversations.get(key)
            logger.info(
                "gw2 ask", extra={"data": {"user_id": user_id, "prior_turns": len(prior)}}
            )
            answer = await deps.agent.ask(
                question,
                UserContext(user_id=user_id, guild_id=guild_id, person_id=result.person_id),
                prior_turns=prior,
                on_progress=progress,
            )
            if result.reservation_id is not None:
                # ledger.settle swallows its own errors (logs + lets the
                # reservation expire) so a settle failure can never break the
                # answer path below. If ask() raised instead, we never reach
                # here — the reservation simply expires (conservative).
                await ledger.settle(
                    await deps.pool.get(), result.reservation_id, answer.trace.cost_usd
                )
            if answer.is_clean:
                # Log-and-continue: a session-store bug must never eat an
                # answer that was already computed and paid for.
                try:
                    deps.conversations.append(key, question, answer.text)
                except Exception:
                    logger.exception("conversation append failed")
```

(The gate-denial early return above this stays untouched — denials never reach the store.)

5. In `GW2Bot.__init__`, add to the `BotDeps(...)` construction, after `client_factory=client_factory,`:

```python
            conversations=ConversationStore(
                ttl_s=settings.conversation_ttl_s,
                max_turns=settings.conversation_max_turns,
                answer_max_chars=settings.conversation_answer_max_chars,
            ),
```

6. Run `grep -rn "BotDeps(" src tests` — the only construction sites should be `GW2Bot.__init__` and the test `_deps` helper, both now updated. If any other site appears, add the `conversations=` argument there the same way.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_discord_bot.py -v`
Expected: all PASS (new and pre-existing).

- [ ] **Step 5: Commit**

```bash
ruff check . && git add src/gw2mcp/agent/adapters/discord_bot.py tests/test_discord_bot.py && git commit -m "feat: /gw2 follow-ups replay per-user conversation session"
```

---

### Task 5: /reset command

**Files:**
- Modify: `src/gw2mcp/agent/adapters/discord_render.py` (add copy constant next to the existing ones, e.g. near `UNLINK_DONE`)
- Modify: `src/gw2mcp/agent/adapters/discord_bot.py` (new handler after `handle_setkey` ~line 215; registration in `_register_commands` after the `setkey` command ~line 286)
- Test: `tests/test_discord_bot.py`

**Interfaces:**
- Consumes: `BotDeps.conversations`, `_session_key` (Task 4); `ConversationStore.reset` (Task 1).
- Produces: `handle_reset(interaction, deps: BotDeps) -> None`; `RESET_DONE: str` in `discord_render.py`; slash command `reset`.

- [ ] **Step 1: Write the failing tests**

In `tests/test_discord_bot.py`, add `handle_reset` to the existing `discord_bot` import list and `RESET_DONE` to the existing `discord_render` import list, then append:

```python
async def test_reset_clears_session(settings):
    store = _conv_store(settings)
    agent = FakeAgentCore()
    deps = _deps(settings, agent=agent, conversations=store)
    await handle_ask(FakeInteraction(), "q1", deps)
    inter = FakeInteraction()
    await handle_reset(inter, deps)
    assert inter.sent_messages == [RESET_DONE]
    await handle_ask(FakeInteraction(), "q2", deps)
    assert agent.prior_turns_seen[-1] == []


async def test_reset_without_session_is_idempotent(settings):
    inter = FakeInteraction()
    await handle_reset(inter, _deps(settings))
    assert inter.sent_messages == [RESET_DONE]


async def test_reset_is_ephemeral(settings):
    captured = {}

    class ResetResponse(FakeResponse):
        async def send_message(self, content, *, ephemeral: bool = False) -> None:
            captured["ephemeral"] = ephemeral
            await super().send_message(content, ephemeral=ephemeral)

    inter = FakeInteraction()
    inter.response = ResetResponse()
    await handle_reset(inter, _deps(settings))
    assert captured["ephemeral"] is True
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_discord_bot.py -v -k reset`
Expected: FAIL at import time with `ImportError: cannot import name 'handle_reset'`.

- [ ] **Step 3: Implement**

In `src/gw2mcp/agent/adapters/discord_render.py`, next to the other user-facing copy constants:

```python
RESET_DONE = "Conversation cleared — your next /gw2 starts fresh."
```

In `src/gw2mcp/agent/adapters/discord_bot.py`:

1. Add `RESET_DONE` to the existing `discord_render` import.
2. After `handle_setkey`, add:

```python
async def handle_reset(interaction, deps: BotDeps) -> None:
    user_id = str(interaction.user.id)
    guild_id = str(interaction.guild_id) if interaction.guild_id is not None else None
    deps.conversations.reset(_session_key(user_id, guild_id))
    await interaction.response.send_message(RESET_DONE, ephemeral=True)
```

3. In `_register_commands`, after the `setkey` command:

```python
        @self.tree.command(name="reset", description="Forget our current conversation")
        async def reset(interaction: discord.Interaction) -> None:
            await handle_reset(interaction, self._deps)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_discord_bot.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
ruff check . && git add src/gw2mcp/agent/adapters/discord_bot.py src/gw2mcp/agent/adapters/discord_render.py tests/test_discord_bot.py && git commit -m "feat: /reset command clears the conversation session"
```

---

### Task 6: Full-suite verification + manual smoke test

**Files:** none created; fixes only if the suite surfaces regressions.

**Interfaces:** none — this task gates the branch on everything above.

- [ ] **Step 1: Run the full test suite**

Run: `pytest -q`
Expected: all PASS. Integration tests that need Postgres (`test_db_privileges_integration`, `test_admission_integration`) may skip if the DB isn't up — skips are fine, failures are not.

- [ ] **Step 2: Run lint**

Run: `ruff check .`
Expected: clean. Fix and re-run if not.

- [ ] **Step 3: Commit any fixes**

Only if Steps 1-2 required changes:

```bash
git add -A && git commit -m "fix: post-suite cleanups for session memory"
```

- [ ] **Step 4: Manual Discord smoke test (human runs the bot — do NOT start it yourself)**

Ask the user to restart their Discord bot and verify:
1. `/gw2 what is a skyscale?` → answer arrives (ephemeral).
2. `/gw2 how do I unlock it?` → answer shows it understood "it" = skyscale (session replay works).
3. `/reset` → "Conversation cleared — your next /gw2 starts fresh."
4. `/gw2 how do I unlock it?` → answer asks for clarification or guesses without skyscale context (session actually cleared).
5. Bot logs show `prior_turns` counts of 0, 1, 0 for asks 1, 2, 4.

Note: the new `reset` command only appears in Discord after the command tree syncs (the bot syncs on startup; a re-invite is not needed, but Discord can take a minute to show new commands).
