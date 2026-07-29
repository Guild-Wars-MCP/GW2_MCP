# Security & Compliance Hardening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement the confirmed findings from `docs/credible-challenge-security-compliance.md`: atomic spend/rate admission, honest revocation plus a real account-deletion path, an enforced data-retention lifecycle, database privilege isolation, removal of runtime-superuser dependence, retirement of Discord `/setkey`, and explicit bounds on all untrusted inputs.

**Architecture:** A `budget_ledger` reservation table guarded by Postgres advisory locks makes admission atomic across processes; a background retention sweeper owns all pruning; a new hardening migration encodes RLS + revokes + a least-privilege `gw2mcp_app` role; `/account` gains a confirmed delete-my-data flow; `/setkey` becomes a pointer to `/account`. All fixes are TDD'd, with real-Postgres concurrency tests behind the existing `integration` marker.

**Tech Stack:** Python 3.12, asyncpg, FastMCP/Starlette, discord.py, Supabase Postgres 17, pytest (`integration` marker = needs local Supabase on 127.0.0.1:54322).

## Verification verdicts (do not re-litigate; evidence in the challenge doc + session notes)

| Challenge | Verdict | Product decision (user-approved 2026-07-27) |
|---|---|---|
| 1 Spending atomicity | CONFIRMED (worse: accounting fails open; REPL ungated) | Fix with ledger + advisory locks. REPL stays ungated — document as operator exemption. |
| 2 Revocation | CONFIRMED (README:85 overclaims; code honest) | `/unlink` stays disconnect-only with fixed copy; new delete path = `/account` page button. |
| 3 Retention | CONFIRMED (`mcp_tool_calls` args claim REFUTED — name only) | Keep questions truncated to 2000 chars, 90-day sweeper retention, 0600 file perms. |
| 4 DB isolation | CONFIRMED (zero RLS/grants in migrations) | RLS + revokes + default-privilege migration; keep tables in `public`. |
| 5 Superuser runtime | CONFIRMED | `gw2mcp_app` role + production startup guard; local dev unchanged. |
| 6 /setkey | CONFIRMED on validation (E2E-encryption claim REFUTED) | Retire `/setkey`; command replies with `/account` URL. |
| 7 Input bounds | CONFIRMED (no body limit, no question bound, no per-round tool cap) | Bound everything per Task 17–19. |

## Global Constraints

Copied from the challenge brief's Regression Constraints — every task must preserve:

- purpose-scoped HMAC tokens (`auth/linktoken.py` purposes: `link`, `account`, `account-session`, `account-csrf`, `account-flash`)
- browser nonce binding for OAuth callbacks; session-bound CSRF checks (`jti` match)
- escaped HTML + `webutil.page` security headers (CSP `default-src 'none'`, no-store)
- parameterized SQL only; no `SECURITY DEFINER`
- GW2 keys ride in `Authorization: Bearer` headers, never URLs; never logged
- in-memory-only caching of private GW2 account responses (never `cache_entries`)
- fail-closed behavior when auth or persistence is unavailable
- rejection of spoofed remote `gw2mcp_person_id` metadata
- wiki/API grounding + citation behavior; Discord ephemeral responses for private info
- `uv run pytest -q` and `uv run ruff check src tests eval` green after every task
- Migrations are applied by the USER (`supabase migration up`) — write them, tell the user, never run them yourself. Never start servers yourself.
- Commit after every task with a conventional-commit message.

---

## Phase A — Atomic spend admission (Challenge 1)

### Task 1: `budget_ledger` migration

**Files:**
- Create: `supabase/migrations/20260727000000_budget_ledger.sql`

**Interfaces:**
- Produces: table `budget_ledger(reservation_id uuid pk, amount_usd numeric(10,6) not null, state text check in ('reserved','settled'), created_at timestamptz default now(), updated_at timestamptz default now())`, index `budget_ledger_created_idx (created_at)`. Tasks 2–4 and the sweeper (Task 7) depend on these exact names.

- [ ] **Step 1: Write the migration**

```sql
-- Budget reservation ledger (credible-challenge C1). Admission reserves an
-- estimated cost atomically under an advisory lock; the run settles the
-- reservation with actual cost. The monthly budget is the sum of settled
-- rows plus still-live (unexpired) reservations, so concurrent admissions
-- cannot all claim the same remaining capacity, and a write-failing DB now
-- fails CLOSED (no reservation insert -> no admission).
create table if not exists budget_ledger (
    reservation_id  uuid primary key,
    amount_usd      numeric(10,6) not null,
    state           text not null check (state in ('reserved', 'settled')),
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now()
);
create index if not exists budget_ledger_created_idx on budget_ledger (created_at);

-- Backfill the current month's committed spend so the budget sum is
-- continuous across the cutover from sum(run_traces.cost_usd).
insert into budget_ledger (reservation_id, amount_usd, state, created_at)
select run_id, coalesce(cost_usd, 0), 'settled', created_at
from run_traces
where created_at >= date_trunc('month', now())
on conflict (reservation_id) do nothing;
```

- [ ] **Step 2: Ask the user to apply it** (`supabase migration up`). Do not run it yourself.
- [ ] **Step 3: Commit** — `git add supabase/migrations/20260727000000_budget_ledger.sql && git commit -m "feat: budget_ledger reservation table for atomic spend admission"`

### Task 2: ledger settle helper + settings

**Files:**
- Create: `src/gw2mcp/agent/ledger.py`
- Modify: `src/gw2mcp/common/settings.py` (after `monthly_budget_usd`, line ~98)
- Test: `tests/test_ledger.py`

**Interfaces:**
- Produces: `async def settle(pool, reservation_id: str, actual_usd: float | None) -> None`; constants `LOCK_CLASS = 1735735917` (int4-safe app id), `BUDGET_LOCK_KEY = 1`, `PERSON_LOCK_CLASS = 1735735918`. Settings: `budget_reserve_usd: float = 0.25`, `budget_reservation_ttl_s: float = 600.0`.
- Consumes: nothing new.

- [ ] **Step 1: Write the failing test**

```python
"""tests/test_ledger.py"""
import uuid
import pytest
from gw2mcp.agent import ledger


class RecordingPool:
    def __init__(self):
        self.calls = []

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        return "UPDATE 1"


@pytest.mark.asyncio
async def test_settle_updates_amount_and_state():
    pool = RecordingPool()
    rid = str(uuid.uuid4())
    await ledger.settle(pool, rid, 0.0123)
    sql, args = pool.calls[0]
    assert "update budget_ledger" in sql
    assert "state = 'settled'" in sql
    assert args == (uuid.UUID(rid), 0.0123)


@pytest.mark.asyncio
async def test_settle_none_cost_settles_zero():
    pool = RecordingPool()
    rid = str(uuid.uuid4())
    await ledger.settle(pool, rid, None)
    assert pool.calls[0][1][1] == 0.0


@pytest.mark.asyncio
async def test_settle_swallows_db_errors():
    class BrokenPool:
        async def execute(self, *a):
            raise ConnectionError("down")

    # Settle failure must not break an answer; the reservation expires instead
    # (conservative direction: blocks spend, never uncaps it).
    await ledger.settle(BrokenPool(), str(uuid.uuid4()), 0.01)
```

- [ ] **Step 2: Run** `uv run pytest tests/test_ledger.py -q` — expect FAIL (module missing).
- [ ] **Step 3: Implement `src/gw2mcp/agent/ledger.py`**

```python
"""Budget reservation ledger (credible-challenge C1).

Admission (gating.py) inserts a 'reserved' row inside an advisory-locked
transaction; this module settles it with the actual run cost afterwards. An
unsettled reservation counts against the budget until
budget_reservation_ttl_s elapses, so a crashed run's hold self-releases —
that expiry IS the documented reconciliation policy (fail toward blocking
spend, never toward uncapping it).
"""

from __future__ import annotations

import logging
import uuid

logger = logging.getLogger(__name__)

# Two-arg advisory-lock keys: (classid, objid), both int4.
LOCK_CLASS = 1735735917  # global budget lock
BUDGET_LOCK_KEY = 1
PERSON_LOCK_CLASS = 1735735918  # per-person MCP gate lock (objid = hashtext(person_id))

_SETTLE_SQL = (
    "update budget_ledger set amount_usd = $2, state = 'settled',"
    " updated_at = now() where reservation_id = $1"
)


async def settle(pool, reservation_id: str, actual_usd: float | None) -> None:
    """Idempotent: re-settling overwrites amount; missing row is a no-op.
    Failure is logged, never raised — the reservation then expires on its own."""
    try:
        await pool.execute(_SETTLE_SQL, uuid.UUID(reservation_id), float(actual_usd or 0.0))
    except Exception:
        logger.exception(
            "failed to settle budget reservation; it will expire",
            extra={"data": {"reservation_id": reservation_id}},
        )
```

- [ ] **Step 4: Add settings** in `src/gw2mcp/common/settings.py` directly under `monthly_budget_usd`:

```python
    # C1 atomic admission: estimated per-run reservation, and how long an
    # unsettled reservation keeps counting against the budget (crashed-run
    # reconciliation policy — see agent/ledger.py).
    budget_reserve_usd: float = 0.25
    budget_reservation_ttl_s: float = 600.0
```

- [ ] **Step 5: Run** `uv run pytest tests/test_ledger.py -q` — expect PASS. Then `uv run ruff check src tests`.
- [ ] **Step 6: Commit** — `git commit -m "feat: budget ledger settle helper + reservation settings"`

### Task 3: atomic AdmissionGate + Discord settle wiring

**Files:**
- Modify: `src/gw2mcp/agent/gating.py` (whole `check()` + `_GATE_SQL` + `GateResult` + `Pool` protocol)
- Modify: `src/gw2mcp/agent/adapters/discord_bot.py:111-137` (`handle_ask`)
- Test: `tests/test_gating.py` (rework FakePool), `tests/test_discord_bot.py`

**Interfaces:**
- Produces: `GateResult` gains `reservation_id: str | None = None` (set only on ALLOW). `AdmissionGate.check(pool, user_id, guild_id)` signature unchanged. `Pool` protocol becomes `acquire()`-based.
- Consumes: `ledger.LOCK_CLASS`, `ledger.BUDGET_LOCK_KEY`, `ledger.settle`, settings from Task 2, table from Task 1.

- [ ] **Step 1: Rework `tests/test_gating.py` FakePool and add failing tests.** Replace the existing `FakePool` with a fake that models `acquire()`/transaction/conn and records executes; keep every existing verdict test passing against it (they only exercise `check()`'s return). New fake:

```python
class FakeConn:
    def __init__(self, row, fail=False):
        self._row = row
        self._fail = fail
        self.executed: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql, *args):
        if self._fail:
            raise ConnectionError("boom")
        return self._row

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        return "INSERT 0 1"

    def transaction(self):
        import contextlib

        @contextlib.asynccontextmanager
        async def tx():
            yield

        return tx()


class FakePool:
    def __init__(self, row, fail=False):
        self.conn = FakeConn(row, fail)

    def acquire(self):
        import contextlib

        @contextlib.asynccontextmanager
        async def acq():
            yield self.conn

        return acq()
```

New tests (append):

```python
@pytest.mark.asyncio
async def test_allow_inserts_reservation_and_returns_id():
    pool = FakePool(row_under_limits())  # reuse the module's canned-allow row helper
    result = await AdmissionGate(make_settings()).check(pool, "u1", None)
    assert result.verdict is Verdict.ALLOW
    assert result.reservation_id is not None
    inserts = [e for e in pool.conn.executed if "insert into budget_ledger" in e[0]]
    assert len(inserts) == 1


@pytest.mark.asyncio
async def test_denied_inserts_no_reservation():
    row = row_under_limits() | {"month_spend": 999.0}
    pool = FakePool(row)
    result = await AdmissionGate(make_settings()).check(pool, "u1", None)
    assert result.verdict is Verdict.BUDGET_EXCEEDED
    assert result.reservation_id is None
    assert not [e for e in pool.conn.executed if "budget_ledger" in e[0]]


@pytest.mark.asyncio
async def test_advisory_lock_taken_before_read():
    pool = FakePool(row_under_limits())
    await AdmissionGate(make_settings()).check(pool, "u1", None)
    assert any("pg_advisory_xact_lock" in e[0] for e in pool.conn.executed)
```

(Adapt `row_under_limits()` / `make_settings()` to whatever helpers the file already uses — keep the twelve existing verdict assertions intact.)

- [ ] **Step 2: Run** `uv run pytest tests/test_gating.py -q` — expect FAIL.
- [ ] **Step 3: Implement in `gating.py`.** Update the module docstring (the "read-then-decide" limitation paragraph is now false — replace with a sentence describing lock+reserve). Code:

```python
from gw2mcp.agent.ledger import BUDGET_LOCK_KEY, LOCK_CLASS


class Pool(Protocol):
    def acquire(self): ...


@dataclass(frozen=True)
class GateResult:
    verdict: Verdict
    person_id: str | None = None
    tier: str | None = None
    reservation_id: str | None = None
```

`_GATE_SQL`: replace the `month_spend` subquery (keep the other five columns byte-identical):

```sql
  (select coalesce(sum(amount_usd), 0) from budget_ledger
    where created_at >= date_trunc('month', now())
      and (state = 'settled'
           or created_at >= now() - make_interval(secs => $5))) as month_spend,
```

`check()`:

```python
    async def check(self, pool: Pool | None, user_id: str, guild_id: str | None) -> GateResult:
        if pool is None:
            return GateResult(Verdict.UNAVAILABLE)
        s = self._settings
        try:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    # Serializes admission across coroutines AND processes; the
                    # lock releases at commit. Admission requires a successful
                    # WRITE, so a write-failing DB fails closed.
                    await conn.execute(
                        "select pg_advisory_xact_lock($1, $2)", LOCK_CLASS, BUDGET_LOCK_KEY
                    )
                    row = await conn.fetchrow(
                        _GATE_SQL,
                        user_id,
                        float(s.rate_limit_user_window_s),
                        guild_id,
                        float(s.rate_limit_guild_window_s),
                        float(s.budget_reservation_ttl_s),
                    )
                    verdict_result = self._decide(row, s, guild_id)
                    if verdict_result.verdict is not Verdict.ALLOW:
                        return verdict_result
                    reservation_id = str(uuid.uuid4())
                    await conn.execute(
                        "insert into budget_ledger (reservation_id, amount_usd, state)"
                        " values ($1, $2, 'reserved')",
                        uuid.UUID(reservation_id),
                        s.budget_reserve_usd,
                    )
                    return GateResult(
                        Verdict.ALLOW,
                        person_id=verdict_result.person_id,
                        tier=verdict_result.tier,
                        reservation_id=reservation_id,
                    )
        except Exception:
            logger.exception("admission gate query failed; failing closed")
            return GateResult(Verdict.UNAVAILABLE)
```

Extract the existing verdict comparisons (lines 98–114) unchanged into `def _decide(self, row, s, guild_id) -> GateResult` (returns results without `reservation_id`). Add `import uuid` at top.

- [ ] **Step 4: Wire settle in `discord_bot.handle_ask`.** Inside the `async with deps.user_locks[user_id]:` block, after `answer = await deps.agent.ask(...)`:

```python
            if result.reservation_id is not None:
                await ledger.settle(
                    await deps.pool.get(), result.reservation_id, answer.trace.cost_usd
                )
```

Import: `from gw2mcp.agent import ledger`. (If `ask` raises unexpectedly, the reservation simply expires — conservative.)

- [ ] **Step 5: Update `tests/test_discord_bot.py`.** The fake gate results there need `reservation_id`; add a test that a successful ask settles the reservation (fake pool records the update SQL). The `test_same_user_serialized_different_users_concurrent` assertion (`agent2.max_concurrent == 2`) STAYS — cross-user concurrency is still allowed; correctness now comes from the DB lock, not serialization. Add a comment there saying exactly that.
- [ ] **Step 6: Run** `uv run pytest tests/test_gating.py tests/test_discord_bot.py tests/test_ledger.py -q` — expect PASS. `uv run ruff check src tests`.
- [ ] **Step 7: Commit** — `git commit -m "feat: atomic budget admission via advisory-locked reservation ledger"`

### Task 4: real-Postgres concurrency tests

**Files:**
- Create: `tests/test_admission_integration.py`

**Interfaces:**
- Consumes: Tasks 1–3 and Task 5's rewritten person gate (write the person-gate test now, marked xfail until Task 5 lands, or order this task after Task 5 — implementer's choice; if xfail, remove the marker in Task 5).

- [ ] **Step 1: Write the tests** (all `@pytest.mark.integration`, skipped unless `postgresql://postgres:postgres@127.0.0.1:54322/postgres` connects; follow `pyproject.toml`'s existing marker). Core cases:

```python
"""Concurrency tests against real Postgres (local Supabase). These FAIL on the
pre-ledger implementation: N concurrent checks near the cap all used to admit."""
import asyncio
import uuid

import pytest

from gw2mcp.agent.gating import AdmissionGate, Verdict
from gw2mcp.common.db import create_pool
from gw2mcp.common.settings import Settings

DSN = "postgresql://postgres:postgres@127.0.0.1:54322/postgres"


async def _pool_or_skip():
    try:
        return await create_pool(DSN, max_size=25)
    except Exception:
        pytest.skip("local Supabase not running")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_concurrent_users_cannot_blow_monthly_budget():
    pool = await _pool_or_skip()
    try:
        await pool.execute("delete from budget_ledger")
        s = Settings(monthly_budget_usd=1.0, budget_reserve_usd=0.30,
                     rate_limit_user_max=1000, rate_limit_guild_max=100000)
        gate = AdmissionGate(s)
        # Budget fits 3 reservations of 0.30 with cap 1.0 (sum must stay < 1.0
        # at admission time). 20 users race; at most ceil sums may admit.
        results = await asyncio.gather(
            *(gate.check(pool, f"user-{i}", None) for i in range(20))
        )
        allowed = [r for r in results if r.verdict is Verdict.ALLOW]
        reserved = await pool.fetchval(
            "select coalesce(sum(amount_usd), 0) from budget_ledger"
        )
        assert float(reserved) < 1.0 + 0.30  # cap + at most one in-flight reserve
        assert len(allowed) <= 4
    finally:
        await pool.execute("delete from budget_ledger")
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_cancelled_run_reservation_expires():
    pool = await _pool_or_skip()
    try:
        await pool.execute("delete from budget_ledger")
        await pool.execute(
            "insert into budget_ledger (reservation_id, amount_usd, state, created_at)"
            " values ($1, 49.99, 'reserved', now() - interval '11 minutes')",
            uuid.uuid4(),
        )
        s = Settings(monthly_budget_usd=50.0, budget_reservation_ttl_s=600.0)
        result = await AdmissionGate(s).check(pool, "u1", None)
        assert result.verdict is Verdict.ALLOW  # stale reservation no longer counts
    finally:
        await pool.execute("delete from budget_ledger")
        await pool.close()
```

Plus: `test_one_person_cannot_race_mcp_tool_limit` — spawn 50 concurrent `PersonGateMiddleware.on_call_tool` equivalents (call the gate helper directly once Task 5 extracts it) against limit 10; assert `select count(*) from mcp_tool_calls where person_id=$1` ≤ 10 and exactly ≤10 admits. Clean up test rows in `finally`.

- [ ] **Step 2: Run** `uv run pytest tests/test_admission_integration.py -q -m integration` with local Supabase up — budget tests PASS against Task 3 code; person-gate test is xfail/skip until Task 5.
- [ ] **Step 3: Commit** — `git commit -m "test: real-Postgres concurrency tests for budget and MCP admission"`

### Task 5: atomic person gate

**Files:**
- Modify: `src/gw2mcp/mcpserver/person_gate.py`
- Modify: `src/gw2mcp/auth/persons.py` (add `get_by_workos_id`)
- Test: `tests/test_person_gate.py`, `tests/test_persons.py`, and un-xfail the Task 4 integration test

**Interfaces:**
- Produces: `persons.get_by_workos_id(pool, workos_user_id) -> PersonRow | None` (SELECT-only). Person gate admits via one advisory-locked transaction; extracted helper `async def admit(conn_pool, person_id: uuid.UUID, tool_name: str, settings) -> None` (raises `ToolError`) so the integration test can call it directly.
- Consumes: `ledger.PERSON_LOCK_CLASS`.

- [ ] **Step 1: Write failing tests.** In `tests/test_person_gate.py`, extend the fake pool with `acquire()`/transaction like Task 3's, then add:

```python
@pytest.mark.asyncio
async def test_count_and_insert_share_one_locked_transaction():
    # FakeConn records order: advisory lock, count, insert — all on ONE conn.
    ...
    assert calls[0][0].startswith("select pg_advisory_xact_lock")
    assert "select count(*)" in calls[1][0]
    assert "insert into mcp_tool_calls" in calls[2][0]


@pytest.mark.asyncio
async def test_oversized_tool_name_rejected_before_db_write():
    # context.message.name = "x" * 200 -> ToolError, and no INSERT executed.
    ...


@pytest.mark.asyncio
async def test_no_inline_prune_on_request_path():
    # No "delete from mcp_tool_calls" statement is issued during admission.
    ...


@pytest.mark.asyncio
async def test_existing_person_resolved_without_upsert():
    # When get_by_workos_id returns a row, no "insert into persons" runs.
    ...
```

Keep the six existing tests passing (fail-closed paths unchanged). In `tests/test_persons.py` add a `get_by_workos_id` returns-None/returns-row pair.

- [ ] **Step 2: Run** `uv run pytest tests/test_person_gate.py tests/test_persons.py -q` — expect FAIL.
- [ ] **Step 3: Implement.** In `persons.py`:

```python
_SELECT_BY_WORKOS = "select person_id, tier from persons where workos_user_id = $1"


async def get_by_workos_id(pool, workos_user_id: str) -> PersonRow | None:
    row = await pool.fetchrow(_SELECT_BY_WORKOS, workos_user_id)
    if row is None:
        return None
    return PersonRow(person_id=str(row["person_id"]), tier=row["tier"])
```

In `person_gate.py`, replace the body between `s = deps.settings` and the final `call_next` with:

```python
            name = getattr(context.message, "name", None)
            if not isinstance(name, str) or not (0 < len(name) <= 128):
                raise ToolError(_UNAVAILABLE)  # generic; never reflect the value
            person = await persons.get_by_workos_id(pool, sub)
            if person is None:  # first call for this sub: create once
                person = await persons.get_or_create_by_workos_id(pool, sub)
            await admit(pool, uuid.UUID(person.person_id), name, s)
```

with the extracted, testable helper:

```python
async def admit(pool, pid: uuid.UUID, tool_name: str, s) -> None:
    """Atomic count+insert under a per-person advisory lock: concurrent calls
    from one person serialize here, across processes. The 7-day prune moved to
    the retention sweeper (common/retention.py) — never on the request path."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "select pg_advisory_xact_lock($1, hashtext($2))",
                PERSON_LOCK_CLASS,
                str(pid),
            )
            row = await conn.fetchrow(_COUNT_SQL, pid, float(s.mcp_person_rate_window_s))
            if row["n"] >= s.mcp_person_rate_max:
                raise ToolError(_RATE_LIMITED)
            await conn.execute(
                "insert into mcp_tool_calls (person_id, tool) values ($1, $2)",
                pid,
                tool_name,
            )
```

Import `PERSON_LOCK_CLASS` from `gw2mcp.agent.ledger`. Delete the inline `delete from mcp_tool_calls` statement.

- [ ] **Step 4: Run** unit + integration: `uv run pytest tests/test_person_gate.py tests/test_persons.py -q && uv run pytest tests/test_admission_integration.py -q -m integration` — all PASS.
- [ ] **Step 5: Commit** — `git commit -m "fix: person gate admits atomically under per-person advisory lock"`

---

## Phase B — Retention & minimization (Challenge 3)

### Task 6: trace truncation, 0600 JSONL, discord logger pin

**Files:**
- Modify: `src/gw2mcp/agent/core.py:92-99` (RunTrace construction), `:157` (error truncation)
- Modify: `src/gw2mcp/agent/tracelog.py:22-29` (`write_json_line`)
- Modify: `src/gw2mcp/common/settings.py` (Observability block), `src/gw2mcp/common/logging.py` (`setup_logging`)
- Test: `tests/test_agent_core.py`, `tests/test_tracelog_files.py` (new)

**Interfaces:**
- Produces: settings `trace_question_max_chars: int = 2000`, `trace_error_max_chars: int = 500`, `trace_retention_days: int = 90`, `retention_sweep_interval_s: float = 21600.0` (Task 7 consumes the last two).

- [ ] **Step 1: Failing tests.** `tests/test_tracelog_files.py`:

```python
import os
import stat
import sys

import pytest

from gw2mcp.agent.tracelog import write_json_line
from gw2mcp.agent.types import RunTrace


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_jsonl_created_owner_only(tmp_path):
    path = tmp_path / "runs.jsonl"
    write_json_line(RunTrace(question="q", model_id="m"), str(path))
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600
```

In `tests/test_agent_core.py` add: a run with a 10,000-char question persists/logs a `trace.question` of exactly 2000 chars (assert via the recorded insert args AND the JSONL line), and an exception whose str() is 5,000 chars yields `trace.error` ≤ 500 + a marker (use the existing fake provider/pool plumbing).

- [ ] **Step 2: Run** — expect FAIL.
- [ ] **Step 3: Implement.**
  - `core.py` RunTrace construction: `question=question[: self._settings.trace_question_max_chars],` (the LLM still receives the full `question` variable — only the trace copy is truncated).
  - `core.py:157`: `trace.error = f"{type(exc).__name__}: {exc}"[: self._settings.trace_error_max_chars]`.
  - `tracelog.write_json_line`: replace `file.open("a", ...)` with fd-based open so the mode applies at create time:

```python
    fd = os.open(str(file), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, default=str) + "\n")
```

  - `logging.setup_logging`: add `logging.getLogger("discord").setLevel(logging.INFO)` with comment `# Pin: discord.py DEBUG logs raw gateway payloads, which include modal values.`
  - Add the four settings under `# Observability`.
- [ ] **Step 4: Run** `uv run pytest tests/test_agent_core.py tests/test_tracelog_files.py -q` — PASS. Ruff.
- [ ] **Step 5: Commit** — `git commit -m "fix: bound trace contents, owner-only run log, pin discord logger level"`

### Task 7: retention sweeper

**Files:**
- Create: `src/gw2mcp/common/retention.py`
- Modify: `src/gw2mcp/agent/adapters/discord_bot.py` (`setup_hook`/`close`), `src/gw2mcp/mcpserver/deps.py` (start/stop beside the pool)
- Test: `tests/test_retention.py`

**Interfaces:**
- Produces: `async def sweep(pool, settings, *, run_log_path: str | None = None) -> dict[str, int]`; `async def sweep_forever(lazy_pool, settings) -> None` (cancellable task body).
- Consumes: settings from Task 6; `budget_ledger` from Task 1. This task also OWNS the 7-day `mcp_tool_calls` prune removed in Task 5.

- [ ] **Step 1: Failing tests** (`tests/test_retention.py`): with a RecordingPool, `sweep()` issues exactly four DELETEs — `run_traces` older than `trace_retention_days`, `mcp_tool_calls` older than 7 days, `cache_entries` with `expires_at < now()`, `budget_ledger` older than last month — and returns parsed counts. Plus a JSONL test: a file with one old line (`started_at` 2025) and one fresh line is rewritten to only the fresh line, mode still 0o600. Plus: `sweep` with `pool=None` returns `{}` without raising.
- [ ] **Step 2: Run** — FAIL.
- [ ] **Step 3: Implement**

```python
"""Scheduled data-retention sweeper (credible-challenge C3): the ONLY place
prune/delete maintenance runs — never on a request path. See
docs/data-retention.md for the policy this enforces."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

_STATEMENTS: list[tuple[str, str]] = [
    ("run_traces",
     "delete from run_traces where created_at < now() - make_interval(days => $1)"),
    ("mcp_tool_calls",
     "delete from mcp_tool_calls where created_at < now() - interval '7 days'"),
    ("cache_entries", "delete from cache_entries where expires_at < now()"),
    ("budget_ledger",
     "delete from budget_ledger"
     " where created_at < date_trunc('month', now()) - interval '1 month'"),
]


def _count(status: str) -> int:
    try:
        return int(status.rsplit(" ", 1)[-1])
    except (ValueError, IndexError):
        return 0


async def sweep(pool, settings, *, run_log_path: str | None = None) -> dict[str, int]:
    if pool is None:
        return {}
    counts: dict[str, int] = {}
    for name, sql in _STATEMENTS:
        args = (settings.trace_retention_days,) if name == "run_traces" else ()
        counts[name] = _count(await pool.execute(sql, *args))
    if run_log_path:
        counts["runs_jsonl"] = prune_jsonl(run_log_path, settings.trace_retention_days)
    return counts


def prune_jsonl(path: str, retention_days: int) -> int:
    file = Path(path)
    if not file.exists():
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    kept, dropped = [], 0
    for line in file.read_text(encoding="utf-8").splitlines():
        try:
            started = datetime.fromisoformat(json.loads(line)["started_at"])
        except Exception:
            kept.append(line)  # unparseable lines are kept, never destroyed
            continue
        if started >= cutoff:
            kept.append(line)
        else:
            dropped += 1
    if dropped:
        tmp = file.with_suffix(".tmp")
        fd = os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(kept) + ("\n" if kept else ""))
        os.replace(tmp, file)
    return dropped


async def sweep_forever(lazy_pool, settings, *, run_log_path: str | None = None) -> None:
    while True:
        try:
            counts = await sweep(await lazy_pool.get(), settings, run_log_path=run_log_path)
            if any(counts.values()):
                logger.info("retention sweep", extra={"data": counts})
        except Exception:
            logger.exception("retention sweep failed; will retry next interval")
        await asyncio.sleep(settings.retention_sweep_interval_s)
```

Wiring — `discord_bot.GW2Bot.setup_hook`: `self._sweep_task = asyncio.create_task(retention.sweep_forever(self._deps.pool, self._settings, run_log_path=self._settings.run_log_path))`; in `close()`: cancel it before pool close. `mcpserver/deps.py`: start the same task (no `run_log_path`) where the pool is created; cancel in the holder's shutdown path (mirror however the pool is closed there — inspect `deps.py` and follow its lifecycle; if it has no shutdown hook, store the task on the deps object and note that process exit reaps it).

- [ ] **Step 4: Run** `uv run pytest tests/test_retention.py -q` — PASS. Full suite + ruff.
- [ ] **Step 5: Commit** — `git commit -m "feat: scheduled retention sweeper owns all pruning"`

### Task 8: retention docs + stale-doc corrections

**Files:**
- Create: `docs/data-retention.md`
- Modify: `README.md` (Observability section, ~220-225), `specs/gw2-agentic-ai-spec.md:147,155-157`

- [ ] **Step 1: Write `docs/data-retention.md`** covering, per data store (`run_traces`, `mcp_tool_calls`, `budget_ledger`, `cache_entries`, `persons`/`identities`, `logs/runs.jsonl`, `eval/results/*.jsonl`): what is collected, purpose (rate limiting / cost accounting / debugging), retention period (90 days traces & JSONL; 7 days tool calls; previous-month ledger; TTL cache; persons until deletion), access boundary (direct Postgres + local filesystem; no Data API), deletion behavior (`/account` delete: person row removed, traces anonymized in place, tool calls deleted; JSONL covered by age-out only — per-user JSONL deletion is NOT supported and is listed as a residual limitation; eval results are operator artifacts). State explicitly: none of this claims GDPR/CCPA/SOC 2/HIPAA compliance.
- [ ] **Step 2: Fix `specs/gw2-agentic-ai-spec.md`**: line 147 SQLite→Postgres; replace the §7 "No user PII stored beyond Discord user IDs" and "No secret ever appears in logs" sentences with accurate ones referencing `docs/data-retention.md`.
- [ ] **Step 3: README Observability**: add retention summary + link to the doc.
- [ ] **Step 4:** `uv run pytest -q` (docs shouldn't break it), commit — `git commit -m "docs: data retention policy; correct stale PII/storage claims"`

---

## Phase C — Revocation (Challenge 2)

### Task 9: honest /unlink copy + post-unlink state tests

**Files:**
- Modify: `README.md:85`, `src/gw2mcp/agent/adapters/discord_bot.py:279` (command description), `src/gw2mcp/agent/adapters/discord_render.py:243` (`UNLINK_DONE`)
- Test: `tests/test_persons.py`

- [ ] **Step 1: Failing test** (integration-style against fakes): after `unlink_discord`, `set_gw2_key`-stored ciphertext still resolves via `get_gw2_key`; use a stateful FakePool that actually tracks the two tables (dict-backed), asserting: identity gone, person + key intact, second unlink returns False (idempotency), and unlinking user B's id never touches user A's rows.
- [ ] **Step 2:** Run — FAIL (no stateful fake yet) — then implement the fake and confirm the assertions describe CURRENT behavior (these tests document the product model, they don't change code).
- [ ] **Step 3: Copy fixes.**
  - README:85 → `` 6. `/whoami` shows the current link status; `/unlink` disconnects Discord only — your account, stored GW2 API key, and history remain (delete them any time from the /account page). ``
  - Command description → `"Disconnect Discord from your account (data is kept)"`
  - `UNLINK_DONE` → `"Discord disconnected. Your account, stored GW2 API key, and history remain — manage or delete them on the /account page. Use /link any time to re-link."`
- [ ] **Step 4:** Update `tests/test_discord_render.py` / `test_discord_bot.py` string assertions. Run full suite + ruff. Commit — `git commit -m "fix: /unlink copy matches actual disconnect-only behavior"`

### Task 10: `delete_person_data`

**Files:**
- Modify: `src/gw2mcp/auth/persons.py`
- Test: `tests/test_persons.py`

**Interfaces:**
- Produces: `async def delete_person_data(pool, person_id: str) -> bool` (True if a person row was deleted; idempotent). Task 11 consumes it.

- [ ] **Step 1: Failing tests**: stateful FakePool asserts (a) traces for the person are anonymized (person_id/user_id/guild_id nulled, question replaced) but their `cost_usd` rows remain; (b) `mcp_tool_calls` rows for the person deleted; (c) person row deleted → identities cascade (fake models the cascade); (d) second call returns False; (e) other persons' rows untouched.
- [ ] **Step 2:** Run — FAIL.
- [ ] **Step 3: Implement** in `persons.py`:

```python
async def delete_person_data(pool, person_id: str) -> bool:
    """Full account-data deletion (credible-challenge C2). One transaction:
    traces are anonymized in place (cost rows must survive for the monthly
    budget sum); tool-call telemetry is deleted; the person row goes last so
    identities cascade. Idempotent — a second call deletes nothing."""
    pid = uuid.UUID(person_id)
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "update run_traces set person_id = null, user_id = null,"
                " guild_id = null, question = '[deleted]' where person_id = $1",
                pid,
            )
            await conn.execute("delete from mcp_tool_calls where person_id = $1", pid)
            status = await conn.execute("delete from persons where person_id = $1", pid)
            return status == "DELETE 1"
```

- [ ] **Step 4:** Run + ruff, commit — `git commit -m "feat: delete_person_data clears credentials, identities and telemetry"`

### Task 11: /account delete flow

**Files:**
- Modify: `src/gw2mcp/mcpserver/account_routes.py` (`_account_html` + new route)
- Test: `tests/test_account_routes.py`

**Interfaces:**
- Consumes: `persons.delete_person_data` (Task 10), existing CSRF/session helpers (`_session`, `verify_token`, `webutil.origin_ok`, `_simple`).

- [ ] **Step 1: Failing tests** (mirror `tests/test_account_routes.py`'s existing request-plumbing fakes):
  - GET `/account` page HTML contains a `Delete account data` form posting to `/account/delete` with the csrf hidden input.
  - POST `/account/delete` without `confirm=yes` returns a confirmation page (contains the phrase `permanently delete` and a second form with `confirm` value `yes`), and deletes nothing.
  - POST with `confirm=yes` + valid csrf/session: calls `delete_person_data`, calls `deps.gw2account.invalidate_person(person_id)`, response deletes the session cookie and says data was deleted.
  - Bad origin / missing session / csrf-jti mismatch → 403/400, nothing deleted (reuse the /account/key test patterns).
  - Idempotency: second confirmed POST still renders success ("nothing left to delete" path allowed).
- [ ] **Step 2:** Run — FAIL.
- [ ] **Step 3: Implement.** In `_account_html`, append after the clear-key form:

```python
    parts.append(
        "<hr><form method='post' action='/account/delete'>"
        f"{csrf_input}"
        "<button type='submit'>Delete account data</button></form>"
    )
```

New route in `register_account_routes` (same guards as `/account/key`, byte-for-byte pattern):

```python
    @mcp.custom_route("/account/delete", methods=["POST"])
    async def account_delete(request: Request) -> Response:
        deps = await holder.get()
        s = deps.settings
        if not webutil.origin_ok(request, s):
            return _simple("Request rejected", "Please reload /account and try again.", 403)
        sess = _session(request, s)
        if sess is None:
            return _simple(*_EXPIRED, 400)
        form = await request.form()
        csrf = verify_token(
            s.link_signing_key, "account-csrf", str(form.get("csrf", "")), now=time.time()
        )
        if csrf is None or csrf.get("jti") != sess["jti"]:
            return _simple("Request rejected", "Please reload /account and try again.", 403)
        if str(form.get("confirm", "")) != "yes":
            body = (
                "<h2>Delete account data?</h2>"
                "<p>This will permanently delete your stored GW2 API key, Discord "
                "link, and account record, and anonymize your question history. "
                "This cannot be undone.</p>"
                "<form method='post' action='/account/delete'>"
                f"<input type='hidden' name='csrf' value='{html.escape(str(form.get('csrf', '')))}'>"
                "<input type='hidden' name='confirm' value='yes'>"
                "<button type='submit'>Yes, delete everything</button></form>"
                "<p><a href='/account'>Cancel</a></p>"
            )
            return webutil.page(body)
        try:
            pool = deps.pool
            if pool is None:
                raise ConnectionError("no pool")
            person = await persons.get_by_workos_id(pool, sess["workos_id"])
            if person is not None:
                await persons.delete_person_data(pool, person.person_id)
                deps.gw2account.invalidate_person(person.person_id)
        except Exception:
            logger.exception("account deletion failed")  # never logs identifiers
            return _simple(*_UNAVAILABLE, 503)
        resp = _simple(
            "Account data deleted",
            "Your stored key, links, and account record are gone. "
            "Signing in again will create a fresh, empty account.",
        )
        webutil.delete_cookie(resp, SESSION_COOKIE)
        return resp
```

Note: WorkOS AuthKit sessions themselves cannot be revoked server-side from here — the session cookie is cleared and the record it points to is gone; list this residual in the threat model (Task 20).

- [ ] **Step 4:** Run `uv run pytest tests/test_account_routes.py -q` + full suite + ruff. Commit — `git commit -m "feat: confirmed delete-account-data flow on /account"`

---

## Phase D — Retire /setkey (Challenge 6)

### Task 12: /setkey becomes a pointer to /account

**Files:**
- Modify: `src/gw2mcp/agent/adapters/discord_bot.py` (delete `handle_setkey_submit`, `_invalidate_inprocess_account_cache`, the modal; rewrite the `setkey` command), `src/gw2mcp/agent/adapters/discord_render.py` (drop `SETKEY_SAVED`/`SETKEY_CLEARED`/`SETKEY_NOT_LINKED`, add `setkey_retired_message`), `README.md:84,96-98`
- Test: `tests/test_discord_bot.py`, `tests/test_discord_render.py`

- [ ] **Step 1: Failing tests**: `/setkey` with `public_base_url` set replies ephemerally with a message containing `/account` and the words `Discord never processes`; with it unset replies `LINK_NOT_CONFIGURED`; `handle_setkey_submit` no longer exists (remove its tests, including `test_setkey_over_http_does_not_touch_inmemory_cache` — the cross-process invalidation gap disappears with the path).
- [ ] **Step 2:** Run — FAIL.
- [ ] **Step 3: Implement.** `discord_render.py`:

```python
def setkey_retired_message(account_url: str) -> str:
    return (
        "GW2 API key storage has moved to the browser: "
        f"{account_url} — keys are validated with the GW2 API and encrypted at "
        "rest there, and Discord never processes them. A previously stored key "
        "keeps working; manage or remove it on that page."
    )
```

`discord_bot.py` command:

```python
        @self.tree.command(
            name="setkey", description="Manage your GW2 API key (opens /account info)"
        )
        async def setkey(interaction: discord.Interaction) -> None:
            s = self._deps.settings
            if not s.public_base_url:
                await interaction.response.send_message(LINK_NOT_CONFIGURED, ephemeral=True)
                return
            url = f"{s.public_base_url.rstrip('/')}/account"
            await interaction.response.send_message(
                setkey_retired_message(url), ephemeral=True
            )
```

Delete the modal class, `handle_setkey_submit`, `_invalidate_inprocess_account_cache`, and now-unused imports (`encrypt_gw2_key`, the removed render constants). README:84 → `` 5. Manage your GW2 API key from the /account page (link via `/setkey` or `account_info`): keys are validated against the GW2 API before storing and encrypted at rest; Discord never processes them. `` Reconcile README:96-98 to describe the single browser path.
- [ ] **Step 4:** Full suite + ruff. Commit — `git commit -m "feat!: retire Discord /setkey; keys are managed only via /account"`

---

## Phase E — DB isolation & least privilege (Challenges 4–5)

### Task 13: hardening migration

**Files:**
- Create: `supabase/migrations/20260727010000_harden_privileges.sql`

- [ ] **Step 1: Write the migration** (order matters: truncate-then-constrain, role before policies):

```sql
-- Credible-challenge C4/C5: encode isolation in the schema instead of relying
-- on platform defaults. Safe on fresh rebuilds and existing installations.

-- 1. Least-privilege runtime role (password set by the operator:
--    alter role gw2mcp_app password '...'; see docs/deployment.md).
do $$ begin
  if not exists (select from pg_roles where rolname = 'gw2mcp_app') then
    create role gw2mcp_app login;
  end if;
end $$;
grant usage on schema public to gw2mcp_app;
grant select, insert, update, delete on all tables in schema public to gw2mcp_app;
alter default privileges in schema public
  grant select, insert, update, delete on tables to gw2mcp_app;

-- 2. RLS everywhere, with a permissive policy ONLY for the runtime role.
--    Data API roles (anon/authenticated) get no policy -> denied even if a
--    legacy project's default grants exposed these tables.
do $$
declare t text;
begin
  foreach t in array array['cache_entries','name_index','name_index_meta',
                           'poi_index','run_traces','persons','identities',
                           'mcp_tool_calls','budget_ledger'] loop
    execute format('alter table %I enable row level security', t);
    execute format(
      'drop policy if exists gw2mcp_app_all on %I', t);
    execute format(
      'create policy gw2mcp_app_all on %I for all to gw2mcp_app'
      ' using (true) with check (true)', t);
  end loop;
end $$;

-- 3. Revoke Data API roles outright (guarded: absent on plain Postgres).
do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    if exists (select from pg_roles where rolname = r) then
      execute format('revoke all on all tables in schema public from %I', r);
      execute format('revoke usage on schema public from %I', r);
      execute format(
        'alter default privileges in schema public revoke all on tables from %I', r);
    end if;
  end loop;
end $$;
revoke create on schema public from public;

-- 4. Length constraints as defense in depth (app enforces first; truncate
--    any legacy rows so the constraints validate).
update run_traces set question = left(question, 2000) where char_length(question) > 2000;
update run_traces set error = left(error, 500) where char_length(error) > 500;
update mcp_tool_calls set tool = left(tool, 128) where char_length(tool) > 128;
alter table run_traces add constraint run_traces_question_len
  check (char_length(question) <= 2000);
alter table run_traces add constraint run_traces_error_len
  check (error is null or char_length(error) <= 500);
alter table mcp_tool_calls add constraint mcp_tool_calls_tool_len
  check (char_length(tool) <= 128);
alter table identities add constraint identities_external_id_len
  check (char_length(external_id) <= 64);
alter table persons add constraint persons_workos_id_len
  check (char_length(workos_user_id) <= 255);
```

(If the migration is re-runnable-by-accident, the `add constraint` lines would error on second apply; supabase applies each migration once, so plain `add constraint` is correct — do NOT wrap in `if not exists` gymnastics.)

- [ ] **Step 2: Ask the user to apply** (`supabase migration up`) and to run `supabase db reset` acceptance later (Task 20 records both).
- [ ] **Step 3: Commit** — `git commit -m "feat: RLS, Data API revocations, runtime role, and length constraints"`

### Task 14: privilege verification integration tests

**Files:**
- Create: `tests/test_db_privileges_integration.py`

- [ ] **Step 1: Write the tests** (all `@pytest.mark.integration`, same skip helper as Task 4):

```python
TABLES = ["cache_entries", "name_index", "name_index_meta", "poi_index",
          "run_traces", "persons", "identities", "mcp_tool_calls", "budget_ledger"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_data_api_roles_have_no_table_access():
    pool = await _pool_or_skip()
    try:
        for role in ("anon", "authenticated"):
            exists = await pool.fetchval(
                "select exists (select from pg_roles where rolname = $1)", role)
            if not exists:
                continue
            for table in TABLES:
                for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    ok = await pool.fetchval(
                        "select has_table_privilege($1, $2, $3)", role, table, priv)
                    assert not ok, f"{role} has {priv} on {table}"
    finally:
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rls_enabled_everywhere_and_app_role_policied():
    pool = await _pool_or_skip()
    try:
        for table in TABLES:
            rls = await pool.fetchval(
                "select relrowsecurity from pg_class"
                " join pg_namespace n on n.oid = relnamespace"
                " where relname = $1 and n.nspname = 'public'", table)
            assert rls, f"RLS off on {table}"
            has_policy = await pool.fetchval(
                "select exists (select from pg_policy p join pg_class c on c.oid = p.polrelid"
                " where c.relname = $1 and p.polname = 'gw2mcp_app_all')", table)
            assert has_policy, f"no runtime policy on {table}"
    finally:
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_runtime_role_can_do_dml_and_nothing_more():
    pool = await _pool_or_skip()
    try:
        for table in TABLES:
            assert await pool.fetchval(
                "select has_table_privilege('gw2mcp_app', $1, 'SELECT')", table)
        assert not await pool.fetchval("select rolsuper from pg_roles where rolname='gw2mcp_app'")
        assert not await pool.fetchval(
            "select rolbypassrls from pg_roles where rolname='gw2mcp_app'")
        assert not await pool.fetchval(
            "select has_schema_privilege('gw2mcp_app', 'public', 'CREATE')")
    finally:
        await pool.close()
```

- [ ] **Step 2: Run** `uv run pytest tests/test_db_privileges_integration.py -q -m integration` after the user applies Task 13 — PASS.
- [ ] **Step 3: Ask the user to run** `supabase db advisors --local --type security` and `--type performance` (check `--help` first for current syntax); record output for Task 20.
- [ ] **Step 4: Commit** — `git commit -m "test: prove Data API roles are locked out and runtime role is least-privilege"`

### Task 15: deployment docs

**Files:**
- Create: `docs/deployment.md`
- Modify: `.env.example` (DATABASE_URL block), `README.md` (add a Production section pointer)

- [ ] **Step 1: Write `docs/deployment.md`** covering: runtime vs migration credentials (`DATABASE_URL` = `postgresql://gw2mcp_app:<password>@host:5432/postgres` in production; migrations run separately via `supabase migration up` / `supabase db push` with the privileged connection); how to set the role password; `APP_ENV=production` behavior (Task 16's guard); Data API — can be disabled entirely with `[api] enabled = false` in `supabase/config.toml` (recommended: this app never uses PostgREST) or per-project in the Supabase dashboard; reverse-proxy guidance (TLS, `client_max_body_size 256k` mirroring the app-level cap); the single-process assumption is gone for admission (advisory locks) but Discord remains one process per bot token.
- [ ] **Step 2: `.env.example`**: under the `DATABASE_URL` line add commented `# Production: use the gw2mcp_app role, not postgres — see docs/deployment.md` and `# APP_ENV=production`.
- [ ] **Step 3: Commit** — `git commit -m "docs: production deployment, credential separation, Data API guidance"`

### Task 16: superuser startup guard

**Files:**
- Modify: `src/gw2mcp/common/settings.py` (`app_env`), `src/gw2mcp/common/db.py` (`create_pool`, `LazyPool`), plus the three pool call sites: `src/gw2mcp/mcpserver/deps.py:40`, `src/gw2mcp/agent/core.py:81`, `src/gw2mcp/agent/adapters/discord_bot.py:254`
- Test: `tests/test_db.py`

**Interfaces:**
- Produces: `create_pool(dsn, *, min_size=1, max_size=5, forbid_privileged=False)`; `LazyPool(dsn, *, max_size=5, forbid_privileged=False)`. Settings: `app_env: Literal["dev", "production"] = "dev"`. Call sites pass `forbid_privileged=settings.app_env == "production"`.

- [ ] **Step 1: Failing tests** in `tests/test_db.py`: monkeypatch `asyncpg.create_pool` to return a fake pool whose `fetchval` returns True for the privilege query → `create_pool(..., forbid_privileged=True)` raises `RuntimeError` mentioning `gw2mcp_app`, and the fake pool's `close` was awaited; with `forbid_privileged=False` no privilege query runs.
- [ ] **Step 2:** Run — FAIL.
- [ ] **Step 3: Implement** in `db.py`:

```python
_PRIVILEGE_SQL = (
    "select rolsuper or rolbypassrls or rolcreaterole from pg_roles"
    " where rolname = current_user"
)


async def create_pool(
    dsn: str, *, min_size: int = 1, max_size: int = 5, forbid_privileged: bool = False
) -> asyncpg.Pool:
    pool = await asyncpg.create_pool(
        dsn, min_size=min_size, max_size=max_size, init=_init_connection
    )
    if forbid_privileged:
        privileged = await pool.fetchval(_PRIVILEGE_SQL)
        if privileged:
            await pool.close()
            raise RuntimeError(
                "APP_ENV=production refuses a superuser/BYPASSRLS database role — "
                "connect as the gw2mcp_app runtime role (docs/deployment.md)."
            )
    return pool
```

Thread `forbid_privileged` through `LazyPool.__init__`/`get` and the three call sites. Note LazyPool swallows creation errors into retry — that keeps production fail-closed (gates deny while pool is absent) but add a `logger.error` for the RuntimeError case so the misconfiguration is loud, not a silent retry loop.

- [ ] **Step 4:** Full suite + ruff. Commit — `git commit -m "feat: production startup guard rejects privileged database roles"`

---

## Phase F — Untrusted input bounds (Challenge 7)

### Task 17: tool-argument bounds

**Files:**
- Modify: `src/gw2mcp/mcpserver/wiki_tools.py` (query/title bounds), `src/gw2mcp/mcpserver/nameindex.py` + `src/gw2mcp/mcpserver/poi_index.py` (LIKE escaping + bound), `src/gw2mcp/mcpserver/gw2account_tools.py` (character name / name_filter bounds)
- Test: `tests/test_mcp_server.py` (or the per-module test files that already cover these tools — follow existing placement), `tests/test_gw2account_tools.py`

**Interfaces:**
- Produces: module-level constants `MAX_QUERY_CHARS = 300` (wiki), `MAX_NAME_CHARS = 100` (name search), `MAX_CHAR_NAME_CHARS = 50`, `MAX_FILTER_CHARS = 100`; helper `def escape_like(term: str) -> str` in `nameindex.py`, reused by `poi_index.py`.

- [ ] **Step 1: Failing tests**: 300-char query passes, 301 raises `ToolError` containing "too long" and performs NO http/db call (assert fake client not called); `escape_like("100% _luck_")` == `"100\\% \\_luck\\_"`; a `%`-only search matches nothing rather than everything (fake repo receives the escaped pattern and the SQL contains `escape '\'`); 51-char character name → ToolError before any HTTP.
- [ ] **Step 2:** Run — FAIL.
- [ ] **Step 3: Implement.** Boundary check first line of each tool, before cache/HTTP/DB:

```python
if len(query) > MAX_QUERY_CHARS:
    raise ToolError(f"query too long (max {MAX_QUERY_CHARS} characters)")
```

`escape_like`:

```python
def escape_like(term: str) -> str:
    """Neutralize LIKE metacharacters so user text matches literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
```

and change the two LIKE queries to `... like '%' || $2 || '%' escape '\'` with the escaped term. This also fixes the pre-existing btree-overflow path: bounded input can no longer exceed `cache_entries`' index row limit.

- [ ] **Step 4:** Full suite + ruff. Commit — `git commit -m "fix: bound tool string arguments and escape LIKE metacharacters"`

### Task 18: web-layer bounds + request-body limit

**Files:**
- Modify: `src/gw2mcp/auth/linktoken.py` (`verify_token` length precheck), `src/gw2mcp/mcpserver/account_routes.py` (`code` + key length), `src/gw2mcp/mcpserver/link_routes.py` (`code` length), `src/gw2mcp/mcpserver/__main__.py` (wrap app with body limit)
- Create: `src/gw2mcp/mcpserver/bodylimit.py`
- Test: `tests/test_linktoken.py`, `tests/test_account_routes.py`, `tests/test_bodylimit.py`
- Settings: `http_max_body_bytes: int = 262_144`

- [ ] **Step 1: Failing tests**: `verify_token` with a 5,000-char token returns None without HMAC work (monkeypatch `hmac.compare_digest` to fail the test if called); `/account/callback` with a 3,000-char `code` → 400 and no `exchange_code` call; `/account/key` with a 200-char key → the "Key rejected" page and no tokeninfo HTTP call; `bodylimit` ASGI unit test: request with `content-length: 999999` → 413 response without reading the body; chunked body crossing the cap mid-stream → connection receives 413.
- [ ] **Step 2:** Run — FAIL.
- [ ] **Step 3: Implement.**
  - `linktoken.verify_token` first line: `if not token or len(token) > 4096: return None`.
  - Both callbacks: `if not code or len(code) > 2048:` → existing expired/rejected response.
  - `/account/key`: after `key = ...strip()`, `if len(key) > 100: return _simple("Key rejected", "That key was rejected by the GW2 API — check for typos.", 400)` (same copy → no oracle).
  - `bodylimit.py`:

```python
"""ASGI body-size cap (credible-challenge C7): reject oversized requests
before FastMCP buffers/parses them. Pure ASGI so it wraps any app."""

from __future__ import annotations


class BodyLimitMiddleware:
    def __init__(self, app, max_bytes: int) -> None:
        self._app = app
        self._max = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self._app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length")
        if declared is not None:
            try:
                if int(declared) > self._max:
                    return await self._reject(send)
            except ValueError:
                return await self._reject(send)
        seen = 0

        async def limited_receive():
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > self._max:
                    raise _TooLarge()
            return message

        try:
            await self._app(scope, limited_receive, send)
        except _TooLarge:
            await self._reject(send)

    async def _reject(self, send):
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"request body too large"})


class _TooLarge(Exception):
    pass
```

  - `__main__.py`: switch the http branch from `server.run(transport="http", ...)` to building the ASGI app and serving it wrapped (read the current file first; FastMCP exposes `server.http_app()`):

```python
        app = BodyLimitMiddleware(server.http_app(), settings.http_max_body_bytes)
        uvicorn.run(app, host="127.0.0.1", port=port, log_config=None)
```

(keep stdio branch untouched; confirm `http_app()` exists in fastmcp 3.4.4 — if the accessor is named differently, use whatever `server.run` calls internally.)

- [ ] **Step 4:** Full suite + ruff. Commit — `git commit -m "fix: request-body cap, token/code/key length bounds"`

### Task 19: Discord question bound + per-round tool-call cap

**Files:**
- Modify: `src/gw2mcp/agent/adapters/discord_bot.py:266-269`, `src/gw2mcp/agent/core.py` (`_execute_tools`), `src/gw2mcp/agent/toolcall.py` (over-budget result helper)
- Settings: `max_tool_calls_per_round: int = 8`
- Test: `tests/test_agent_core.py`, `tests/test_discord_bot.py`

- [ ] **Step 1: Failing tests**: a fake provider returning 12 tool calls in one round → exactly `max_tool_calls_per_round` are executed and every extra call's result is an `is_error` ToolResult mentioning the round budget (history stays provider-consistent: one result per requested call); `/gw2` command declares `Range[str, 1, 500]` (assert via the registered command's parameter metadata, or unit-test that `handle_ask` is reached only through the bounded declaration — follow how test_discord_bot registers commands today).
- [ ] **Step 2:** Run — FAIL.
- [ ] **Step 3: Implement.**
  - Command signature: `async def ask(interaction: discord.Interaction, question: app_commands.Range[str, 1, 500]) -> None:` (discord enforces it client- and gateway-side; the 500 cap also feeds Task 6's 2000-char trace bound trivially).
  - `toolcall.py`: add a method on `AgentToolExecutor` producing an error result without executing (mirror exactly how `execute` builds its `is_error` results — read the file first and reuse its result-construction code path):

```python
    def over_budget_result(self, tc):
        # Same shape execute() returns on failure, minus the tool invocation.
        ...  # reuse the module's existing error-result constructor verbatim
```

  - `core._execute_tools`, before the gather:

```python
        cap = self._settings.max_tool_calls_per_round
        capped, extra = tool_calls[:cap], tool_calls[cap:]
        results = await asyncio.wait_for(
            asyncio.gather(*(executor.execute(tc) for tc in capped)), timeout=remaining
        )
        return results + [executor.over_budget_result(tc) for tc in extra]
```

(every tool_use still gets a result — Anthropic history stays valid).
- [ ] **Step 4:** Full suite + ruff. Commit — `git commit -m "fix: bound Discord question length and per-round tool fan-out"`

---

## Phase G — Wrap-up

### Task 20: threat model, findings table, full verification

**Files:**
- Create: `docs/threat-model.md`
- Modify: `docs/credible-challenge-security-compliance.md` (append findings table) or create `docs/security-findings-2026-07-27.md` (preferred — the brief is Codex's artifact)

- [ ] **Step 1: Write `docs/threat-model.md`**: trust boundaries (Discord ↔ bot, browser ↔ /account, MCP client ↔ HTTP server, app ↔ Postgres, app ↔ GW2/wiki/WorkOS APIs); protected assets (GW2 key ciphertext + Fernet key, WorkOS/Discord identifiers, question history, monthly budget); attackers (spam/DoS from Discord or MCP, curious Data API caller, compromised dependency); accepted residual risks — MUST include: REPL adapter is ungated by design (operator-only); JSONL per-user deletion unsupported (age-out only); WorkOS AuthKit sessions not server-revocable from /account delete; eval/results JSONL is an operator artifact; Fernet key is a single app-wide secret (no KMS); budget overshoot bounded by one `budget_reserve_usd` under-estimate per concurrent run.
- [ ] **Step 2: Findings table** (`docs/security-findings-2026-07-27.md`): one row per challenge-1..7 hypothesis with status (confirmed/mitigated/rejected/accepted), evidence pointer, files changed, verification performed, residual risk. Include the two REFUTED sub-claims (mcp_tool_calls args; E2E-encryption copy) as `rejected`.
- [ ] **Step 3: Full verification** (record every command + result in the findings doc):

```sh
uv run pytest -q
uv run pytest -q -m integration        # with local Supabase up
uv run ruff check src tests eval
uvx pip-audit --path .venv/lib/python3.12/site-packages
supabase db advisors --local --type security     # check --help first
supabase db advisors --local --type performance
```

Ask the USER to run `supabase db reset` (fresh-rebuild path) and re-run the integration tests against it; record both fresh and upgraded results.
- [ ] **Step 4: Update memory + commit** — `git commit -m "docs: threat model and security findings report"`

---

## Self-review notes

- Spec coverage: C1→Tasks 1-5, C2→9-11, C3→6-8, C4→13-14, C5→13,15,16, C6→12, C7→17-19, deliverables→20. Challenge 7's "provider/tool/tier fields" covered by Task 13 CHECK constraints + Task 5 name bound; "excessive parallelism" by Task 19; "Unicode" cases: use `char_length` (codepoints) everywhere, tests should include an emoji-padded boundary case in Tasks 17-18.
- Type consistency: `GateResult.reservation_id: str | None` (Task 3) is what `handle_ask` (Task 3) and tests (Task 4) read; `ledger.settle(pool, reservation_id: str, actual_usd: float | None)` matches both call sites; `persons.get_by_workos_id` (Task 5) is reused in Task 11's delete route.
- Known look-before-you-code spots (flagged in-task): fastmcp `http_app()` accessor name (Task 18), `toolcall.py` error-result constructor (Task 19), `deps.py` lifecycle for the sweeper task (Task 7), existing test helper names in `test_gating.py` (Task 3).
