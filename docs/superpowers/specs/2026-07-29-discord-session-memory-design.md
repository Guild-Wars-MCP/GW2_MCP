# Discord Conversation Session Memory — Design

**Date:** 2026-07-29
**Status:** Approved (brainstorming complete)

## Problem

Every `/gw2` invocation runs `AgentCore.ask` (`src/gw2mcp/agent/core.py`), which
builds a brand-new history: `history = [self._provider.user_message(question)]`.
Nothing carries over between invocations, so a follow-up question ("what about
the second one?") arrives with zero context and the bot doesn't know what the
user is talking about. Answers are ephemeral, so the prior answer isn't even
visible in the channel for the user to quote back.

## Decisions (from brainstorming)

1. **Usage pattern:** quick follow-ups within minutes. Session state lives in
   bot memory with a short TTL; losing sessions on bot restart is acceptable.
2. **Reset:** auto-expiry (TTL + turn cap) plus an explicit `/reset` command
   for topic switches.
3. **Approach:** condensed transcript replay — store the last N
   question/answer *text* pairs per user and replay them as plain
   user/assistant messages on follow-ups. Rejected: retaining full
   provider-native history (quadratic token cost, provider-locked,
   unserializable opaque objects) and summarize-and-carry (extra LLM call per
   turn that a 5-turn cap doesn't need).

## Architecture & Components

Four pieces, each with one job:

### 1. `ConversationStore` (new: `src/gw2mcp/agent/conversation.py`)

The only stateful piece. An in-memory dict mapping a session key to a bounded
deque of `(question, answer_text)` pairs plus a last-activity timestamp.

API:
- `get(key) -> list[QAPair]` — returns `[]` and purges if expired
- `append(key, question, answer)` — extends TTL, truncates stored answer,
  drops oldest pair past the turn cap
- `reset(key)` — deletes the session

Knows nothing about Discord or LLMs. New `Settings` fields:

| Setting | Default | Purpose |
|---|---|---|
| `conversation_ttl_s` | 1800 | Session expiry, measured from last activity |
| `conversation_max_turns` | 5 | Max stored Q/A pairs (deque bound) |
| `conversation_answer_max_chars` | 4000 | Truncation of stored answers so long multi-chunk answers can't bloat future prompts |

### 2. Provider seam: `assistant_message`

One new method on the `LLMProvider` protocol (`src/gw2mcp/agent/providers/base.py`):
`assistant_message(text) -> Any`, mirroring the existing `user_message`. Both
concrete providers (`anthropic_provider.py`, `openai_compat.py`) implement it
as a plain `{"role": "assistant", "content": text}` turn. Seeded prior turns
are plain text, so the raw-message/thinking-block round-trip machinery is
untouched — that only matters within a live run.

### 3. `AgentCore.ask` stays stateless

Gains one optional parameter: `prior_turns: Sequence[tuple[str, str]] | None = None`
(plain `(question, answer)` pairs — `QAPair` is a `NamedTuple` in
`conversation.py` that satisfies this structurally, so the core never imports
the store module).
When present, history is seeded as alternating user/assistant text turns
before the new question:

```
[user(q1), assistant(a1), ..., user(qN), assistant(aN), user(new question)]
```

No other logic changes — wrap-up, round-cap, and trace paths are untouched.
This preserves the existing dependency direction: the core receives context
from the adapter (like `UserContext`) and never learns Discord concepts. If an
HTTP surface later wants conversations, it brings its own store and keying.

### 4. Discord adapter owns the policy

- `BotDeps` gains `conversations: ConversationStore`.
- `handle_ask` reads prior turns before calling `ask()` and appends the new
  pair after a clean answer.
- New `/reset` command (handler `handle_reset`) clears the session with an
  ephemeral confirmation.
- Session key: `f"{user_id}:{guild_id or 'dm'}"` — the same user in two guilds
  gets two independent conversations, matching the ephemeral per-context feel.

## Data Flow

1. `/gw2 question` → defer ephemeral → per-user lock → admission gate check
   (unchanged — every follow-up is a normal budgeted run).
2. `prior = conversations.get(key)` — inside the lock, so a rapid double-ask
   can't interleave read/append. Expired or absent → `[]` (fresh conversation).
3. `agent.ask(question, user_context, prior_turns=prior, on_progress=...)` —
   seeded history, then the tool loop runs exactly as today.
4. Answer returns → ledger settle → `conversations.append(key, question,
   answer.text)` for clean answers only (see Error Handling); stored answer
   truncated to `conversation_answer_max_chars`.
5. Chunked ephemeral reply, as today.

## Session Lifecycle

- **Born** on the first clean answer; **extended** on each subsequent one (TTL
  measured from last activity, so an active conversation never dies mid-flow).
- **Capped** at the last `conversation_max_turns` pairs (deque drops oldest).
- **Dies** by TTL expiry, `/reset`, or bot restart.
- Expiry is lazy (checked on `get()`), plus an opportunistic sweep of expired
  sessions during `append()` when the store exceeds a fixed threshold (module
  constant, 1000 sessions) — memory stays bounded without a background task.

## Cost & Observability

- Worst case adds ~5 truncated Q/A pairs (~3–4k tokens) of input per
  follow-up. The admission gate and per-run reservation already price every
  run fail-closed — no budget-code changes.
- No `RunTrace` schema change (avoids a DB migration). `handle_ask` logs
  `prior_turns=N` (extending its structured logging, adding a log statement if
  none fits) so follow-ups are distinguishable from fresh asks when debugging.

## Error Handling

Rule: **only clean answers enter the session.**

- Skip `append` when `trace.error` is set, `trace.timed_out` is true, or the
  text is the refusal sentinel. A failed run leaves the session exactly as it
  was — no apology text or refusals poisoning the next prompt.
- The rule lives in one place: a new `Answer.is_clean` property in `types.py`
  (`trace.error is None and not trace.timed_out and text is not the refusal
  sentinel`). The refusal sentinel moves from `core.py` to `types.py` as
  `REFUSAL_TEXT` (core imports it back), so the adapter never imports private
  sentinel constants and there is no types→core circular import.
- Gate denial returns before any store access.
- `append` is wrapped in a log-and-continue guard (same philosophy as
  `ledger.settle`): a store bug must never eat an answer that has already been
  computed and paid for.
- `/reset` is idempotent — resetting a nonexistent session still confirms.
- Bot restart → next ask is simply fresh. Provider switch mid-session is a
  non-event: text pairs are provider-neutral.

## Testing

- `ConversationStore` unit tests with an injected clock: TTL expiry, turn-cap
  eviction, answer truncation, reset, size-threshold sweep.
- `AgentCore` tests via the fake provider: `prior_turns` seeds history in
  exact `[user, assistant, ..., user]` order; `prior_turns=None` behaves
  identically to today (regression guard).
- Shape tests for `assistant_message` on both providers.
- `handle_ask` tests using the existing `FakeAgentCore`
  (`tests/test_discord_bot.py`): follow-up passes prior turns; error, timeout,
  and refusal answers are not appended; denied runs don't touch the store;
  `/reset` clears; a raising store doesn't break answer delivery.
- Manual Discord smoke test at the end (also covers the still-open Discord
  smoke item from earlier work).

## Out of Scope

- Persistent (DB-backed) conversation history and cross-restart resumption.
- Conversation summarization.
- `RunTrace` schema changes / DB migrations.
- Sessions for non-Discord surfaces (HTTP MCP) — the core seam supports them,
  but no store or keying is built for them here.
- A "New conversation" button on answers (`/reset` covers the need; a
  button can be added later without design changes).
