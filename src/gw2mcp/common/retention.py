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
