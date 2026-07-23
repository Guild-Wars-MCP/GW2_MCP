"""AdmissionGate: rate limits, budget kill-switch, fail-closed behavior."""

from __future__ import annotations

from decimal import Decimal

from gw2mcp.agent.gating import AdmissionGate, Verdict


class FakePool:
    def __init__(self, month_spend=0, user_count=0, guild_count=0, raises=False):
        self._row = {
            "month_spend": month_spend,
            "user_count": user_count,
            "guild_count": guild_count,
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
    assert await gate.check(pool, "u1", "g1") is Verdict.ALLOW


async def test_user_rate_limited(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(user_count=settings.rate_limit_user_max)
    assert await gate.check(pool, "u1", "g1") is Verdict.USER_RATE_LIMITED


async def test_guild_rate_limited(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(guild_count=settings.rate_limit_guild_max)
    assert await gate.check(pool, "u1", "g1") is Verdict.GUILD_RATE_LIMITED


async def test_dm_skips_guild_check(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(guild_count=10_000)
    assert await gate.check(pool, "u1", None) is Verdict.ALLOW


async def test_budget_exceeded_wins_over_rate_limits(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(
        month_spend=Decimal(str(settings.monthly_budget_usd)),
        user_count=10_000,
    )
    assert await gate.check(pool, "u1", "g1") is Verdict.BUDGET_EXCEEDED


async def test_no_pool_fails_closed(settings):
    gate = AdmissionGate(settings)
    assert await gate.check(None, "u1", "g1") is Verdict.UNAVAILABLE


async def test_query_error_fails_closed(settings):
    gate = AdmissionGate(settings)
    pool = FakePool(raises=True)
    assert await gate.check(pool, "u1", "g1") is Verdict.UNAVAILABLE
