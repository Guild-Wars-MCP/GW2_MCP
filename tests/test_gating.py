"""AdmissionGate: rate limits, budget kill-switch, fail-closed behavior."""

from __future__ import annotations

from decimal import Decimal

from gw2mcp.agent.gating import AdmissionGate, Verdict


class FakePool:
    def __init__(
        self,
        month_spend=0,
        user_count=0,
        guild_count=0,
        person_id=None,
        tier=None,
        person_count=0,
        raises=False,
    ):
        self._row = {
            "month_spend": month_spend,
            "user_count": user_count,
            "guild_count": guild_count,
            "person_id": person_id,
            "tier": tier,
            "person_count": person_count,
        }
        self._raises = raises
        self.queries: list[tuple] = []

    async def fetchrow(self, query, *args):
        self.queries.append(args)
        if self._raises:
            raise ConnectionError("db down")
        return self._row


async def test_allows_under_all_limits(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(month_spend=Decimal("1.50"), user_count=4, guild_count=29)
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.ALLOW


async def test_user_rate_limited(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(user_count=settings.rate_limit_user_max)
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.USER_RATE_LIMITED


async def test_guild_rate_limited(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(guild_count=settings.rate_limit_guild_max)
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.GUILD_RATE_LIMITED


async def test_dm_skips_guild_check(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(guild_count=10_000)
    assert (await gate.check(pool, "u1", None)).verdict is Verdict.ALLOW


async def test_budget_exceeded_wins_over_rate_limits(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(
        month_spend=Decimal(str(settings.monthly_budget_usd)),
        user_count=10_000,
    )
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.BUDGET_EXCEEDED


async def test_no_pool_fails_closed(settings):
    gate = AdmissionGate(settings)
    assert (await gate.check(None, "u1", "g1")).verdict is Verdict.UNAVAILABLE


async def test_query_error_fails_closed(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(raises=True)
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.UNAVAILABLE


import uuid

PID = uuid.uuid4()


async def test_linked_user_gets_tier_limit_not_anonymous_limit(settings):
    gate = AdmissionGate(settings)
    # over the anonymous cap (5) but under the linked cap (20) — allowed
    pool = FakePool(person_id=PID, tier="linked", person_count=settings.rate_limit_user_max)
    result = await gate.check(pool, "u1", "g1")
    assert result.verdict is Verdict.ALLOW
    assert result.person_id == str(PID)
    assert result.tier == "linked"


async def test_linked_user_over_tier_limit(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(person_id=PID, tier="linked", person_count=settings.rate_limit_tier_linked_max)
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.USER_RATE_LIMITED


async def test_unknown_tier_falls_back_to_anonymous_max(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(person_id=PID, tier="mystery", person_count=settings.rate_limit_user_max)
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.USER_RATE_LIMITED


async def test_unlinked_user_keeps_anonymous_behavior(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(user_count=settings.rate_limit_user_max)
    result = await gate.check(pool, "u1", "g1")
    assert result.verdict is Verdict.USER_RATE_LIMITED
    assert result.person_id is None


async def test_budget_exceeded_still_wins_for_linked_users(settings):
    from decimal import Decimal

    gate = AdmissionGate(settings)
    pool = FakePool(
        month_spend=Decimal(str(settings.monthly_budget_usd)), person_id=PID, tier="admin"
    )
    assert (await gate.check(pool, "u1", "g1")).verdict is Verdict.BUDGET_EXCEEDED
