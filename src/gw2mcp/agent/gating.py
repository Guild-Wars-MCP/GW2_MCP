"""Admission control for adapters fronting the agent core (spec §6.6):
per-user/per-guild rate limits and the global monthly budget kill-switch,
enforced as one aggregate query over run_traces — no counters table, correct
across restarts. Adapter-agnostic on purpose: lives beside core.py, not under
adapters/, so a future web adapter can reuse it.

Fail-closed: no pool, or any query error, denies the request. Known
limitation: this is a read-then-decide check against already-persisted
traces, so concurrent asks can briefly exceed a cap — the Discord adapter
serializes each user's own asks to cover the common case (see discord_bot).
"""

from __future__ import annotations

import logging
from enum import Enum
from typing import Protocol

from gw2mcp.common.settings import Settings

logger = logging.getLogger(__name__)


class Pool(Protocol):
    async def fetchrow(self, query: str, *args): ...


class Verdict(Enum):
    ALLOW = "allow"
    USER_RATE_LIMITED = "user_rate_limited"
    GUILD_RATE_LIMITED = "guild_rate_limited"
    BUDGET_EXCEEDED = "budget_exceeded"
    UNAVAILABLE = "unavailable"


_GATE_SQL = """
select
  (select coalesce(sum(cost_usd), 0) from run_traces
    where created_at >= date_trunc('month', now())) as month_spend,
  (select count(*) from run_traces
    where user_id = $1 and created_at >= now() - make_interval(secs => $2)) as user_count,
  (select count(*) from run_traces
    where guild_id = $3 and created_at >= now() - make_interval(secs => $4)) as guild_count
"""


class AdmissionGate:
    """Stateless — every check is a fresh query; nothing to reset or warm."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def check(self, pool: Pool | None, user_id: str, guild_id: str | None) -> Verdict:
        if pool is None:
            return Verdict.UNAVAILABLE
        s = self._settings
        try:
            row = await pool.fetchrow(
                _GATE_SQL,
                user_id,
                float(s.rate_limit_user_window_s),
                guild_id,
                float(s.rate_limit_guild_window_s),
            )
        except Exception:
            logger.exception("admission gate query failed; failing closed")
            return Verdict.UNAVAILABLE
        # cost_usd is numeric -> Decimal; compare as float explicitly.
        if float(row["month_spend"] or 0) >= s.monthly_budget_usd:
            return Verdict.BUDGET_EXCEEDED
        if row["user_count"] >= s.rate_limit_user_max:
            return Verdict.USER_RATE_LIMITED
        if guild_id is not None and row["guild_count"] >= s.rate_limit_guild_max:
            return Verdict.GUILD_RATE_LIMITED
        return Verdict.ALLOW
