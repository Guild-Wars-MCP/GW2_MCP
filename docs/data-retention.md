# Data Retention Policy

This document describes what gw2mcp collects, why, how long it is kept, who
can reach it, and how it is deleted. It is a factual description of the
current implementation, not a compliance certification. **This project makes
no claim of GDPR, CCPA, SOC 2, or HIPAA compliance.**

## Enforcement mechanism

All age-based pruning happens in one place: `src/gw2mcp/common/retention.py`,
run on a fixed interval (`retention_sweep_interval_s`, default 21,600s / 6h)
by `retention.sweep_forever`. Nothing else in the codebase deletes or prunes
these rows/files on a request path — see the module's own docstring.

The sweeper is started by whichever process owns the database pool for the
life of the run:

- **Discord bot** (`GW2Bot.setup_hook` in `src/gw2mcp/agent/adapters/discord_bot.py`):
  starts the sweeper and passes `run_log_path` so `logs/runs.jsonl` is pruned
  too.
- **Standalone HTTP MCP server** (`ServerDeps.build(start_sweeper=True)` in
  `src/gw2mcp/mcpserver/deps.py`, the default): starts its own sweeper over
  the four DB tables. It has no `runs.jsonl` of its own to prune.
- **Embedded in-process MCP server** (the Discord bot's own agent core,
  built via `build_client_factory` in `src/gw2mcp/agent/mcp_client.py`):
  explicitly passes `start_sweeper=False`. The host bot's `setup_hook`
  sweeper already covers the same tables; a second loop would just issue the
  same deletes twice every cycle.
- **Standalone terminal REPL** (`src/gw2mcp/agent/adapters/repl.py`) **with
  no `MCP_SERVER_URL` set**: this is an edge case worth stating plainly —
  the REPL never calls `setup_hook` (that's Discord-bot-only) and, for its
  in-memory transport, builds its MCP server with `start_sweeper=False`
  (the same embedded-server code path above). Nothing sweeps in this
  configuration. It is intended for local, short-lived, ad hoc use; anyone
  running the REPL against a long-lived database and expecting rows to age
  out on their own should instead point `MCP_SERVER_URL` at a running
  standalone server (which does sweep) or the Discord bot process.

## Per-store summary

| Store | What is collected | Purpose | Retention |
|---|---|---|---|
| `run_traces` (Postgres) | `run_id`, `created_at`, question text (truncated), `model_id`, round/tool-call counts, token counts, `cost_usd`, `latency_ms`, `timed_out`/`hit_round_cap` flags, error text (truncated), `user_id`/`guild_id` (Discord IDs), `person_id` (linked account) | Cost accounting / budget kill-switch, per-user and per-guild rate limiting, debugging | `trace_retention_days`, default 90 days |
| `logs/runs.jsonl` | Same `RunTrace` record as `run_traces`, one JSON line per run | Local debugging/audit trail alongside the DB row | Same 90-day window, pruned by rewriting the file (see below) |
| `mcp_tool_calls` (Postgres) | `person_id`, `tool` name, `created_at` | Per-person MCP tool-call rate limiting (`mcp_person_rate_max`/`mcp_person_rate_window_s`) | Fixed 7 days (not configurable via settings) |
| `budget_ledger` (Postgres) | `reservation_id`, `amount_usd`, `state` (`reserved`/`settled`), `created_at`, `updated_at` | Atomic budget reservation/settlement for the monthly spend kill-switch | Current calendar month plus the immediately preceding month are kept; anything older than that is deleted every sweep (`delete ... where created_at < date_trunc('month', now()) - interval '1 month'`) |
| `cache_entries` (Postgres) | `namespace`, `key`, JSON `value`, `expires_at`, `created_at` | TTL cache for wiki pages/search and GW2 API static data, prices, and build metadata | Per-row TTL via `expires_at`. Reads already filter `expires_at > now()`, so an expired row is never served even before the sweep runs — the sweep only reclaims storage. |
| `persons` / `identities` (Postgres) | `person_id`, `workos_user_id`, `tier`, `gw2_api_key_ciphertext` (Fernet, encrypted at rest), `prefs`, `created_at`; `identities`: `(provider, external_id)` → `person_id` (e.g. Discord user ID) | Unified identity for linked accounts; encrypted GW2 API key storage for account tools | Kept indefinitely until the person deletes their data — there is no age-based expiry for these tables |
| `eval/results/*.jsonl` | Full eval run records (question, answer, verdict, cost, latency) | Offline accuracy/regression evaluation, operator-run | Not covered by the sweeper at all — these are local operator artifacts (gitignored) that the operator manages by hand, same as any other build output |

### `logs/runs.jsonl` pruning detail

`retention.prune_jsonl` reads the file, keeps any line whose `started_at`
is within the retention window, and — only if at least one line was
dropped — rewrites the file via a `mode=0o600` temp file and atomic
`os.replace`. A line that fails to parse as JSON is always kept rather than
guessed-and-dropped.

### File permissions and pre-existing files

New writes to `logs/runs.jsonl` are opened with `os.open(..., 0o600)`
(`src/gw2mcp/agent/tracelog.py`), and the sweeper's rewritten replacement file
is created the same way. **`os.open`'s mode argument only applies when the
file is created — it has no effect on a file that already exists.** If you
are upgrading a deployment that had a world/group-readable `logs/runs.jsonl`
from before this was added, that file keeps its old permissions until either
(a) the sweeper's next prune rewrites it, or (b) an operator runs a one-time
`chmod 600 logs/runs.jsonl`. Operators upgrading an existing deployment
should run that `chmod` explicitly rather than waiting on the first prune.

## Bounds on what gets persisted

Before a trace is written to either `run_traces` or `logs/runs.jsonl`, the
question is truncated to `trace_question_max_chars` (2000) and any error
text to `trace_error_max_chars` (500) — see `Settings` in
`src/gw2mcp/common/settings.py`. This bounds a pathological question or
exception from blowing up either the JSONL file or the trace row; the full,
untruncated question still reaches the LLM, only the persisted/logged copy
is cut.

## Access boundary

The application reaches all of the tables above only through a direct
`asyncpg` connection (`DATABASE_URL`) — there is no code path that goes
through Supabase's PostgREST/Data API. `logs/runs.jsonl` and
`eval/results/*.jsonl` are plain local files reachable only by whoever has
filesystem access to the host.

That said, none of the migrations applied so far revoke or restrict the
Supabase Data API's `anon`/`authenticated` roles or enable row-level
security on these tables — a legacy or misconfigured Supabase project could
still expose them through the auto-generated REST API even though the
application itself never uses it. Closing that gap is the subject of a
migration (Task 13 of the security-hardening plan,
`supabase/migrations/20260727010000_harden_privileges.sql`, created at
commit `a9968e8` but not yet applied to the dev database at the time of
writing): it enables RLS on every table listed above with a policy scoped
to a new least-privilege `gw2mcp_app` runtime role, and revokes
`anon`/`authenticated` grants outright. Until that migration is applied,
treat "direct Postgres + local filesystem only" as this project's intended
access boundary, not yet a database-enforced one.

## Deletion behavior

**Per-person deletion (`/account` delete) is implemented** — a confirmed
POST to `/account/delete` (Task 11) calls the
`persons.delete_person_data(pool, person_id)` helper, implemented in Task 10.
As implemented:

- The person's `run_traces` rows are **anonymized in place**, not deleted:
  `person_id`, `user_id`, and `guild_id` are nulled and the question text is
  replaced with a placeholder, but `cost_usd` is left untouched so historical
  cost and latency analysis over the audit record is not silently distorted.
  (The monthly budget is unaffected either way — it sums `budget_ledger`,
  which has no `person_id`.) This reaches both rows already keyed by
  `person_id` and pre-link rows (`person_id` null, written before the
  account existed) that carry the person's linked Discord id as `user_id`;
  traces from other Discord accounts the same person may have used, but
  never linked, are out of reach — there is no stored association to find
  them by.
- The person's `mcp_tool_calls` rows are deleted outright.
- The `persons` row is deleted last, so the `identities` foreign key
  (`on delete cascade`) removes their linked Discord/WorkOS identity rows
  with it.
- The operation is idempotent: a second call finds no matching person row
  and deletes nothing further.

**Residual limitation:** `logs/runs.jsonl` has no per-user deletion path —
only the age-based pruning described above. A person who deletes their
account via `/account` will still have their (bounded, truncated) question
and error text in `logs/runs.jsonl` until it ages out of the 90-day window
naturally. This is a known, accepted gap, not an oversight; if it needs to
change, the file would need the same person-scoped rewrite `prune_jsonl`
already does for age, keyed on the trace's `person_id` field instead of its
timestamp.

`eval/results/*.jsonl` is never touched by any deletion flow — it is an
operator artifact, generated by manually running `eval/run_eval.py` against
a fixed question set, and contains no end-user data by construction.

## Compliance disclaimer

Nothing in this document, and nothing in the retention/deletion mechanisms
it describes, constitutes a claim of GDPR, CCPA, SOC 2, or HIPAA compliance.
This is an operational description of what the software actually does today
(and, where explicitly marked, what is designed but not yet implemented).
