"""tests/test_retention.py

The retention sweeper is the ONLY place prune/delete maintenance runs (Task 5
removed the person gate's inline 7-day mcp_tool_calls prune specifically
because this module now owns it) — so these tests pin both the SQL shape and
the "never crash the process" behavior of the periodic loop.
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
from dataclasses import dataclass

import pytest

from gw2mcp.common import retention
from gw2mcp.common.retention import _count, prune_jsonl, sweep, sweep_forever


@dataclass
class _Settings:
    trace_retention_days: int = 90
    retention_sweep_interval_s: float = 21600.0


class RecordingPool:
    """Fake asyncpg-pool-shaped object: records every execute() call and
    returns a scripted "DELETE n" status string per call, in order."""

    def __init__(self, statuses: list[str]) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self._statuses = statuses

    async def execute(self, sql: str, *args) -> str:
        self.calls.append((sql, args))
        return self._statuses[len(self.calls) - 1]


class FakeLazyPool:
    def __init__(self, pool) -> None:
        self._pool = pool

    async def get(self):
        return self._pool


# --- _count -----------------------------------------------------------------


def test_count_parses_delete_status():
    assert _count("DELETE 12") == 12


def test_count_returns_zero_for_garbage():
    assert _count("garbage") == 0
    assert _count("") == 0


# --- sweep(): four DELETEs with correct predicates + parsed counts ----------


async def test_sweep_issues_four_deletes_with_correct_predicates_and_counts():
    pool = RecordingPool(["DELETE 1", "DELETE 2", "DELETE 3", "DELETE 4"])
    settings = _Settings(trace_retention_days=90)

    counts = await sweep(pool, settings)

    assert len(pool.calls) == 4
    (sql0, args0), (sql1, args1), (sql2, args2), (sql3, args3) = pool.calls

    assert "delete from run_traces" in sql0
    assert "created_at <" in sql0
    assert "make_interval(days => $1)" in sql0
    assert args0 == (90,)

    assert "delete from mcp_tool_calls" in sql1
    assert "interval '7 days'" in sql1
    assert args1 == ()

    assert "delete from cache_entries" in sql2
    assert "expires_at < now()" in sql2
    assert args2 == ()

    assert "delete from budget_ledger" in sql3
    assert "date_trunc('month', now())" in sql3
    assert args3 == ()

    assert counts == {
        "run_traces": 1,
        "mcp_tool_calls": 2,
        "cache_entries": 3,
        "budget_ledger": 4,
    }


async def test_sweep_with_none_pool_returns_empty_dict_without_raising():
    settings = _Settings()
    assert await sweep(None, settings) == {}


async def test_sweep_includes_jsonl_prune_count_when_run_log_path_given(tmp_path):
    path = tmp_path / "runs.jsonl"
    old_line = json.dumps({"started_at": "2025-01-01T00:00:00+00:00"})
    fresh_line = json.dumps({"started_at": "2026-07-27T00:00:00+00:00"})
    path.write_text(old_line + "\n" + fresh_line + "\n", encoding="utf-8")

    pool = RecordingPool(["DELETE 0", "DELETE 0", "DELETE 0", "DELETE 0"])
    settings = _Settings(trace_retention_days=90)

    counts = await sweep(pool, settings, run_log_path=str(path))

    assert counts["runs_jsonl"] == 1
    assert path.read_text(encoding="utf-8").splitlines() == [fresh_line]


# --- prune_jsonl --------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_prune_jsonl_keeps_fresh_and_unparseable_drops_old_stays_0600(tmp_path):
    path = tmp_path / "runs.jsonl"
    old_line = json.dumps({"started_at": "2025-01-01T00:00:00+00:00"})
    fresh_line = json.dumps({"started_at": "2026-07-27T00:00:00+00:00"})
    garbage_line = "not json at all"
    path.write_text(
        "\n".join([old_line, fresh_line, garbage_line]) + "\n", encoding="utf-8"
    )

    dropped = prune_jsonl(str(path), retention_days=90)

    assert dropped == 1
    remaining = path.read_text(encoding="utf-8").splitlines()
    assert remaining == [fresh_line, garbage_line]
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600


def test_prune_jsonl_missing_file_returns_zero(tmp_path):
    assert prune_jsonl(str(tmp_path / "missing.jsonl"), retention_days=90) == 0


def test_prune_jsonl_no_old_lines_leaves_file_untouched(tmp_path):
    path = tmp_path / "runs.jsonl"
    fresh_line = json.dumps({"started_at": "2026-07-27T00:00:00+00:00"})
    path.write_text(fresh_line + "\n", encoding="utf-8")

    dropped = prune_jsonl(str(path), retention_days=90)

    assert dropped == 0
    assert path.read_text(encoding="utf-8").splitlines() == [fresh_line]


# --- sweep_forever: cancellable loop that never crashes on error -----------


async def test_sweep_forever_runs_sweep_then_sleeps_until_cancelled():
    pool = RecordingPool(["DELETE 1", "DELETE 0", "DELETE 0", "DELETE 0"])
    lazy_pool = FakeLazyPool(pool)
    settings = _Settings()
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)
        raise asyncio.CancelledError

    orig_sleep = asyncio.sleep
    asyncio.sleep = fake_sleep
    try:
        with pytest.raises(asyncio.CancelledError):
            await sweep_forever(lazy_pool, settings)
    finally:
        asyncio.sleep = orig_sleep

    assert len(pool.calls) == 4  # one full sweep ran before the cancelled sleep
    assert sleep_calls == [settings.retention_sweep_interval_s]


async def test_sweep_forever_swallows_sweep_errors_and_retries(monkeypatch):
    class BrokenPool:
        async def execute(self, *a):
            raise ConnectionError("db down")

    lazy_pool = FakeLazyPool(BrokenPool())
    settings = _Settings()
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    # sweep() raising must not propagate out of sweep_forever except via the
    # (expected) CancelledError from our fake sleep — the whole point is that
    # a DB hiccup can never take the process down.
    with pytest.raises(asyncio.CancelledError):
        await sweep_forever(lazy_pool, settings)

    assert sleep_calls == [settings.retention_sweep_interval_s]


def test_module_docstring_mentions_retention_policy():
    # Guards the "never on a request path" framing surviving refactors.
    assert "retention" in retention.__doc__.lower()
