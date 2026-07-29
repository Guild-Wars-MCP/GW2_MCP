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
