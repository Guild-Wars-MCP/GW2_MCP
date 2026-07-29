"""Run-trace persistence: full-fidelity JSONL line + queryable Postgres row.

The JSONL file is the forensic artifact (every tool call and arg); the
run_traces table is what Phase 2 budget/rate-limit logic will aggregate over.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import uuid
from pathlib import Path

import asyncpg

from gw2mcp.agent.types import RunTrace

logger = logging.getLogger(__name__)


def write_json_line(trace: RunTrace, path: str) -> None:
    record = dataclasses.asdict(trace)
    record["input_tokens"] = trace.input_tokens
    record["output_tokens"] = trace.output_tokens
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    # Owner-only from creation: this JSONL carries full question text and
    # tool args (Challenge 3, data retention). os.open's mode only applies
    # when the file doesn't already exist — an existing wider-permission
    # file is left as-is rather than chmod'd here.
    fd = os.open(str(file), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, default=str) + "\n")


async def persist_run_trace(pool: asyncpg.Pool, trace: RunTrace) -> None:
    try:
        await pool.execute(
            "insert into run_traces (run_id, question, model_id, provider, rounds_used,"
            " tool_call_count, input_tokens, output_tokens, cost_usd, latency_ms,"
            " timed_out, hit_round_cap, error, user_id, guild_id, person_id)"
            " values ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16)",
            uuid.UUID(trace.run_id),
            trace.question,
            trace.model_id,
            trace.provider,
            trace.rounds_used,
            len(trace.tool_calls),
            trace.input_tokens,
            trace.output_tokens,
            trace.cost_usd,
            trace.latency_ms,
            trace.timed_out,
            trace.hit_round_cap,
            trace.error,
            trace.user_id,
            trace.guild_id,
            uuid.UUID(trace.person_id) if trace.person_id else None,
        )
    except Exception:
        # Trace persistence must never take down an answer; JSONL still has it.
        logger.exception("failed to persist run trace", extra={"data": {"run_id": trace.run_id}})
