"""Admission control for adapters fronting the agent core (spec §6.6):
per-user/per-guild rate limits and the global monthly budget kill-switch,
enforced as one aggregate query over run_traces plus the budget_ledger
reservation table — no counters table, correct across restarts.
Adapter-agnostic on purpose: lives beside core.py, not under adapters/, so a
future web adapter can reuse it.

Fail-closed: no pool, or any query error, denies the request. Budget
admission is atomic: check() takes the process-wide advisory lock
(ledger.LOCK_CLASS, ledger.BUDGET_LOCK_KEY) before reading month-to-date
spend, and — on ALLOW — inserts a 'reserved' budget_ledger row for
budget_reserve_usd in the same transaction, before releasing the lock. That
serializes admission across coroutines *and* processes, so concurrent asks
can no longer race past the cap between the read and the write. The caller
settles the reservation with the actual cost once the run completes
(ledger.settle); an unsettled reservation still counts against the budget
until budget_reservation_ttl_s elapses, so a crashed run self-releases
without ever uncapping spend. Identity resolution (discord id → person/tier)
rides in the same query; linked persons are limited per-person by tier,
unlinked users by the anonymous limits.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from gw2mcp.agent.ledger import BUDGET_LOCK_KEY, LOCK_CLASS
from gw2mcp.common.settings import Settings

logger = logging.getLogger(__name__)


class Pool(Protocol):
    def acquire(self): ...


class Verdict(Enum):
    ALLOW = "allow"
    USER_RATE_LIMITED = "user_rate_limited"
    GUILD_RATE_LIMITED = "guild_rate_limited"
    BUDGET_EXCEEDED = "budget_exceeded"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class GateResult:
    verdict: Verdict
    person_id: str | None = None
    tier: str | None = None
    reservation_id: str | None = None


def tier_user_max(settings: Settings, tier: str) -> int:
    # Unknown tier must never widen access — fall back to the anonymous max.
    return {
        "linked": settings.rate_limit_tier_linked_max,
        "trusted": settings.rate_limit_tier_trusted_max,
        "admin": settings.rate_limit_tier_admin_max,
    }.get(tier, settings.rate_limit_user_max)


_GATE_SQL = """
with person as (
  select p.person_id, p.tier
  from identities i join persons p using (person_id)
  where i.provider = 'discord' and i.external_id = $1
)
select
  (select person_id from person) as person_id,
  (select tier from person) as tier,
  (select coalesce(sum(amount_usd), 0) from budget_ledger
    where created_at >= date_trunc('month', now())
      and (state = 'settled'
           or created_at >= now() - make_interval(secs => $5))) as month_spend,
  (select count(*) from run_traces
    where user_id = $1 and created_at >= now() - make_interval(secs => $2)) as user_count,
  (select count(*) from run_traces
    where person_id = (select person_id from person)
      and created_at >= now() - make_interval(secs => $2)) as person_count,
  (select count(*) from run_traces
    where guild_id = $3 and created_at >= now() - make_interval(secs => $4)) as guild_count
"""


class AdmissionGate:
    """Stateless — every check is a fresh query; nothing to reset or warm."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _decide(self, row, s: Settings, guild_id: str | None) -> GateResult:
        person_id = str(row["person_id"]) if row["person_id"] is not None else None
        tier = row["tier"]

        def result(verdict: Verdict) -> GateResult:
            return GateResult(verdict, person_id=person_id, tier=tier)

        # cost_usd is numeric -> Decimal; compare as float explicitly.
        if float(row["month_spend"] or 0) >= s.monthly_budget_usd:
            return result(Verdict.BUDGET_EXCEEDED)
        if person_id is not None:
            if row["person_count"] >= tier_user_max(s, tier):
                return result(Verdict.USER_RATE_LIMITED)
        elif row["user_count"] >= s.rate_limit_user_max:
            return result(Verdict.USER_RATE_LIMITED)
        if guild_id is not None and row["guild_count"] >= s.rate_limit_guild_max:
            return result(Verdict.GUILD_RATE_LIMITED)
        return result(Verdict.ALLOW)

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
