# Discord progress edits + answer timeout raise

**Date:** 2026-07-24
**Status:** Approved

## Problem

Broad research questions time out at the self-imposed 60s `answer_timeout_s`
("Sorry — I couldn't finish researching that within my time limit") even
though Discord's deferred-interaction window is 15 minutes. And while the
agent researches (tool rounds + thinking — phases that produce no
user-visible tokens), the user stares at "thinking…" dead air. True token
streaming doesn't exist on Discord and would only animate the final LLM
call anyway.

## Decision

1. Raise the Discord deployment's timeout via config: `ANSWER_TIMEOUT_S=180`
   in `.env`. The settings default stays 60.0 — REPL and evals keep current
   behavior unless opted in.
2. Add a progress-callback seam to `AgentCore` and have the Discord adapter
   edit the deferred ephemeral message with a status line while the agent
   works.

## 1. Progress seam (`agent/core.py`, `agent/types.py`)

New frozen dataclass in `types.py`:

```python
@dataclass(frozen=True)
class Progress:
    round_no: int          # 1-based round that just requested tools
    max_rounds: int
    tool_calls: list[tuple[str, dict]]   # (name, loggable args) per call
    pages_read: int        # len(executor.citations_seen) so far
```

`AgentCore.ask()` gains a keyword-only parameter
`on_progress: Callable[[Progress], Awaitable[None]] | None = None`.

Firing point: exactly once per round, after an LLM response whose
`stop_reason` requests tools — before the tools execute. Args are passed
through `_loggable_args` (same filter the trace uses). No firing on the
final text response, the wrap-up call, refusals, or timeouts: the answer
(or error copy) edit supersedes any status.

Callback exceptions are caught and logged (`logger.warning`), never
propagated — progress must never break an answer.

## 2. Pure rendering (`agent/adapters/discord_render.py`)

```python
def render_progress(progress: Progress) -> str
```

One line, e.g.:

`🔍 Researching… round 3/8 — get_event_timer("ley-line anomaly"),
wiki_get_page("Hall of Monuments") · 4 pages read`

- Show each tool call as `name("primary arg")` where the primary arg is the
  first string value in its args (omit parens when there is none).
- ` · N pages read` suffix only when `pages_read > 0`
  (singular "1 page read").
- Hard cap: truncate the tool-call list with `, …` so the whole line stays
  ≤ 200 chars — a status line, never a wall.

## 3. Discord wiring (`agent/adapters/discord_bot.py`)

The `/gw2` handler builds an `on_progress` closure around the interaction:

- Throttle: at most one edit per 2.5s (`PROGRESS_EDIT_MIN_INTERVAL_S`),
  monotonic clock; stale updates are **dropped, not queued** (stale status
  has negative value; Discord's edit limit is ~5/5s per channel).
- Ordering guard: a `done` flag set immediately before the final
  answer/error edit; the progress callback checks it before *and* after
  awaiting the edit-throttle decision, so an in-flight progress edit can
  never land after the answer.
- `edit_original_response` failures are swallowed (log at debug) — same
  never-break-the-answer policy as the seam.

## 4. Config

`.env` gains `ANSWER_TIMEOUT_S=180` (documented in `.env.example`).
No settings-default change.

## Non-goals

- No token streaming; no partial-answer edits.
- No REPL progress output.
- No Progress persistence in RunTrace.

## Tests

- `test_agent_core.py`: callback fires once per tool round with correct
  `round_no`/tool names/`pages_read` (via `FakeProvider`); a raising
  callback doesn't break the answer; no firing when the first response is
  text-only.
- `test_discord_render.py`: `render_progress` formatting — primary-arg
  selection, no-args tool, pages suffix singular/plural/zero, 200-char cap.
- `test_discord_bot.py`: progress edit happens; second update inside the
  throttle window is dropped; no progress edit after the final answer
  (done flag); progress-edit exception doesn't affect the answer.
