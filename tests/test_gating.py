"""AdmissionGate: rate limits, budget kill-switch, fail-closed behavior."""

from __future__ import annotations

import contextlib
import uuid
from decimal import Decimal

from gw2mcp.agent.gating import AdmissionGate, Verdict

PID = uuid.uuid4()


def row_under_limits(
    month_spend=0,
    user_count=0,
    guild_count=0,
    person_id=None,
    tier=None,
    person_count=0,
):
    """Canned row that is under every limit for the default `settings` fixture."""
    return {
        "month_spend": month_spend,
        "user_count": user_count,
        "guild_count": guild_count,
        "person_id": person_id,
        "tier": tier,
        "person_count": person_count,
    }


class FakeConn:
    """Records every fetchrow AND execute into one ordered `calls` log, so
    tests can assert relative ordering (lock before read before insert), not
    just that a call happened somewhere."""

    def __init__(self, row, fail=False, fail_execute=False):
        self._row = row
        self._fail = fail
        self._fail_execute = fail_execute
        self.calls: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        if self._fail:
            raise ConnectionError("boom")
        return self._row

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        # Only the reservation INSERT fails — the advisory-lock statement
        # (also an execute()) must still succeed so the failure under test is
        # specifically the write that fail-closed is meant to catch.
        if self._fail_execute and "insert into budget_ledger" in sql:
            raise ConnectionError("execute boom")
        return "INSERT 0 1"

    def transaction(self):
        @contextlib.asynccontextmanager
        async def tx():
            yield

        return tx()


class FakePool:
    def __init__(self, row, fail=False, fail_execute=False):
        self.conn = FakeConn(row, fail, fail_execute)

    def acquire(self):
        @contextlib.asynccontextmanager
        async def acq():
            yield self.conn

        return acq()


async def test_allows_under_all_limits(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(row_under_limits(month_spend=Decimal("1.50"), user_count=4, guild_count=29))
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.ALLOW


async def test_user_rate_limited(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(row_under_limits(user_count=settings.rate_limit_user_max))
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.USER_RATE_LIMITED


async def test_guild_rate_limited(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(row_under_limits(guild_count=settings.rate_limit_guild_max))
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.GUILD_RATE_LIMITED


async def test_dm_skips_guild_check(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(row_under_limits(guild_count=10_000))
    assert (await gate.check(pool, "u1", None)).verdict is Verdict.ALLOW


async def test_budget_exceeded_wins_over_rate_limits(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(
        row_under_limits(
            month_spend=Decimal(str(settings.monthly_budget_usd)),
            user_count=10_000,
        )
    )
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.BUDGET_EXCEEDED


async def test_no_pool_fails_closed(settings):
    gate = AdmissionGate(settings)
    assert (await gate.check(None, "u1", "g1")).verdict is Verdict.UNAVAILABLE


async def test_query_error_fails_closed(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(row_under_limits(), fail=True)
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.UNAVAILABLE


async def test_linked_user_gets_tier_limit_not_anonymous_limit(settings):
    gate = AdmissionGate(settings)
    # over the anonymous cap (5) but under the linked cap (20) — allowed
    pool = FakePool(
        row_under_limits(person_id=PID, tier="linked", person_count=settings.rate_limit_user_max)
    )
    result = await gate.check(pool, "u1", "g1")
    assert result.verdict is Verdict.ALLOW
    assert result.person_id == str(PID)
    assert result.tier == "linked"


async def test_linked_user_over_tier_limit(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(
        row_under_limits(
            person_id=PID, tier="linked", person_count=settings.rate_limit_tier_linked_max
        )
    )
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.USER_RATE_LIMITED


async def test_unknown_tier_falls_back_to_anonymous_max(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(
        row_under_limits(person_id=PID, tier="mystery", person_count=settings.rate_limit_user_max)
    )
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.USER_RATE_LIMITED


async def test_unlinked_user_keeps_anonymous_behavior(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(row_under_limits(user_count=settings.rate_limit_user_max))
    result = await gate.check(pool, "u1", "g1")
    assert result.verdict is Verdict.USER_RATE_LIMITED
    assert result.person_id is None


async def test_budget_exceeded_still_wins_for_linked_users(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(
        row_under_limits(
            month_spend=Decimal(str(settings.monthly_budget_usd)), person_id=PID, tier="admin"
        )
    )
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.BUDGET_EXCEEDED


async def test_allow_inserts_reservation_and_returns_id(settings):
    pool = FakePool(row_under_limits())
    result = await AdmissionGate(settings).check(pool, "u1", None)
    assert result.verdict is Verdict.ALLOW
    assert result.reservation_id is not None
    inserts = [c for c in pool.conn.calls if "insert into budget_ledger" in c[0]]
    assert len(inserts) == 1
    insert_args = inserts[0][1]
    # Pin the inserted row to the returned reservation, and the reserved
    # amount to settings.budget_reserve_usd — if either drifts, ledger.settle
    # would silently no-op (missing-row settle is a designed no-op) and every
    # run would flat-count budget_reserve_usd instead of its real cost.
    assert result.reservation_id == str(insert_args[0])
    assert insert_args[1] == settings.budget_reserve_usd


async def test_denied_inserts_no_reservation(settings):
    row = row_under_limits() | {"month_spend": 999.0}
    pool = FakePool(row)
    result = await AdmissionGate(settings).check(pool, "u1", None)
    assert result.verdict is Verdict.BUDGET_EXCEEDED
    assert result.reservation_id is None
    assert not [c for c in pool.conn.calls if "insert into budget_ledger" in c[0]]


async def test_advisory_lock_taken_before_read(settings):
    pool = FakePool(row_under_limits())
    await AdmissionGate(settings).check(pool, "u1", None)
    calls = pool.conn.calls
    lock_idx = next(i for i, c in enumerate(calls) if "pg_advisory_xact_lock" in c[0])
    read_idx = next(i for i, c in enumerate(calls) if "with person as" in c[0])
    insert_idx = next(i for i, c in enumerate(calls) if "insert into budget_ledger" in c[0])
    assert lock_idx < read_idx < insert_idx


async def test_reservation_insert_failure_fails_closed(settings):
    # The docstring/comment claim "admission requires a successful WRITE" —
    # a failing reservation INSERT (after a successful read) must still fail
    # closed, not fall back to ALLOW-without-a-reservation.
    pool = FakePool(row_under_limits(), fail_execute=True)
    result = await AdmissionGate(settings).check(pool, "u1", None)
    assert result.verdict is Verdict.UNAVAILABLE
    assert result.reservation_id is None
