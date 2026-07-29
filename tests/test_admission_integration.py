"""Concurrency tests against real Postgres (local Supabase). These FAIL on the
pre-ledger implementation: N concurrent checks near the cap all used to admit.

Skipped (not errored) whenever the fixture can't run cleanly: local Supabase
unreachable, OR reachable but the relevant migration hasn't been applied yet
(the table doesn't exist). Both are self-skipping so `uv run pytest -q` stays
green without any marker deselection.

The person-gate race test below (`test_one_person_cannot_race_mcp_tool_limit`)
calls Task 5's extracted `person_gate.admit()` helper directly against
mcp_tool_calls (migration 20260724000000_persons_identities) — a separate
table from budget_ledger, so it uses its own `_pool_or_skip` table check.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from fastmcp.exceptions import ToolError

from gw2mcp.agent import ledger
from gw2mcp.agent.gating import AdmissionGate, Verdict
from gw2mcp.common.db import create_pool
from gw2mcp.common.settings import Settings
from gw2mcp.mcpserver.person_gate import admit

DSN = "postgresql://postgres:postgres@127.0.0.1:54322/postgres"


async def _pool_or_skip(table: str = "budget_ledger"):
    try:
        pool = await create_pool(DSN, max_size=25)
    except Exception:
        pytest.skip("local Supabase not running")
    try:
        exists = await pool.fetchval(f"select to_regclass('public.{table}')")
    except Exception:
        await pool.close()
        pytest.skip("local Supabase not running")
    if exists is None:
        await pool.close()
        pytest.skip(f"migration for {table} not applied")
    return pool


@pytest.mark.integration
async def test_concurrent_users_cannot_blow_monthly_budget():
    pool = await _pool_or_skip()
    try:
        await pool.execute("delete from budget_ledger")
        s = Settings(
            _env_file=None,
            monthly_budget_usd=1.0,
            budget_reserve_usd=0.30,
            budget_reservation_ttl_s=600.0,
            rate_limit_user_max=1000,
            rate_limit_guild_max=100000,
        )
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
        # Upper bounds only (tolerate scheduling nondeterminism) — the old,
        # unlocked implementation could blow well past these.
        assert float(reserved) < 1.0 + 0.30  # cap + at most one in-flight reserve
        assert len(allowed) <= 4
    finally:
        await pool.execute("delete from budget_ledger")
        await pool.close()


@pytest.mark.integration
async def test_cancelled_run_reservation_expires():
    pool = await _pool_or_skip()
    try:
        await pool.execute("delete from budget_ledger")
        # Amount alone would blow the budget if it still counted — proves
        # the row is actually excluded by TTL, not just coincidentally under
        # budget either way.
        await pool.execute(
            "insert into budget_ledger (reservation_id, amount_usd, state, created_at)"
            " values ($1, $2, 'reserved', now() - interval '11 minutes')",
            uuid.uuid4(),
            55.0,
        )
        s = Settings(
            _env_file=None,
            monthly_budget_usd=50.0,
            budget_reserve_usd=0.25,
            budget_reservation_ttl_s=600.0,
            rate_limit_user_max=1000,
            rate_limit_guild_max=100000,
        )
        result = await AdmissionGate(s).check(pool, "u1", None)
        assert result.verdict is Verdict.ALLOW  # stale reservation no longer counts
    finally:
        await pool.execute("delete from budget_ledger")
        await pool.close()


@pytest.mark.integration
async def test_settle_records_actual_cost_on_ledger_row():
    """reserve -> settle round trip: the row starts 'reserved' at
    budget_reserve_usd and ends 'settled' at the real cost, not the
    estimate."""
    pool = await _pool_or_skip()
    try:
        await pool.execute("delete from budget_ledger")
        s = Settings(
            _env_file=None,
            monthly_budget_usd=50.0,
            budget_reserve_usd=0.30,
            budget_reservation_ttl_s=600.0,
            rate_limit_user_max=1000,
            rate_limit_guild_max=100000,
        )
        gate_result = await AdmissionGate(s).check(pool, "settle-user", None)
        assert gate_result.verdict is Verdict.ALLOW
        assert gate_result.reservation_id is not None

        actual_usd = 0.0421
        await ledger.settle(pool, gate_result.reservation_id, actual_usd)

        row = await pool.fetchrow(
            "select state, amount_usd from budget_ledger where reservation_id = $1",
            uuid.UUID(gate_result.reservation_id),
        )
        assert row is not None
        assert row["state"] == "settled"
        assert float(row["amount_usd"]) == pytest.approx(actual_usd)
    finally:
        await pool.execute("delete from budget_ledger")
        await pool.close()


@pytest.mark.integration
async def test_one_person_cannot_race_mcp_tool_limit():
    """50 concurrent admit() calls for one person against a cap of 10 — the
    old plain aggregate-query gate let concurrent calls race the read, so
    every one of the 50 would see count < 10 and all admit. The per-person
    advisory lock (PERSON_LOCK_CLASS) serializes them instead."""
    pool = await _pool_or_skip(table="mcp_tool_calls")
    pid = uuid.uuid4()
    try:
        await pool.execute("delete from mcp_tool_calls where person_id = $1", pid)
        s = Settings(_env_file=None, mcp_person_rate_max=10, mcp_person_rate_window_s=600.0)
        results = await asyncio.gather(
            *(admit(pool, pid, "some_tool", s) for _ in range(50)),
            return_exceptions=True,
        )
        for r in results:
            if isinstance(r, Exception):
                assert isinstance(r, ToolError), r  # only rate-limit denials, no real errors
        succeeded = [r for r in results if not isinstance(r, Exception)]
        # Deterministic under the advisory lock, not just an upper bound: a
        # regression where admit() denies everything (or the count query
        # breaks so every call rate-limits) must fail this test, not pass it.
        assert len(succeeded) == 10
        count = await pool.fetchval(
            "select count(*) from mcp_tool_calls where person_id = $1", pid
        )
        assert count == 10
    finally:
        await pool.execute("delete from mcp_tool_calls where person_id = $1", pid)
        await pool.close()
