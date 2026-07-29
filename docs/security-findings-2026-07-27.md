# Security Findings Report — 2026-07-27

Answers Deliverable §6 of
[`docs/credible-challenge-security-compliance.md`](credible-challenge-security-compliance.md).
Companion documents:
[`docs/threat-model.md`](threat-model.md) (residual risks in full),
[`docs/data-retention.md`](data-retention.md),
[`docs/deployment.md`](deployment.md).

Baseline reviewed: `c9466d0`. Work delivered on branch
`worktree-security-hardening`, commits `f006940..abf7c7d` (+ this report).

**No GDPR, CCPA, SOC 2, or HIPAA compliance is claimed.**

---

## Summary

| # | Hypothesis | Status |
|---|---|---|
| C1 | Spending guard is not atomic | **Confirmed — mitigated** (and *worse* than alleged: accounting failed **open**) |
| C2 | Revocation does not match the user promise | **Confirmed — mitigated** |
| C3 | No data-retention or deletion boundary | **Confirmed — mitigated** |
| C3-a | `mcp_tool_calls` stores tool *arguments* | **Rejected — false** |
| C4 | DB isolation is not encoded in migrations | **Mitigated — pending migration apply** |
| C5 | Runtime depends on a superuser | **Mitigated — pending migration apply** |
| C6 | `/setkey` stores an unvalidated secret | **Confirmed — mitigated** (retired) |
| C6-a | `/setkey` copy claimed end-to-end encryption | **Rejected — no such claim existed** |
| C7 | Untrusted inputs are unbounded | **Confirmed — mitigated** |
| X1 | Cost accounting failed **open** (not found by the brief) | **Confirmed — mitigated** |
| X2 | REPL bypassed the gate entirely (not found by the brief) | **Confirmed — accepted** |
| X3 | Person gate upserted before rate-checking (not found by the brief) | **Confirmed — mitigated** |
| X4 | `run_traces.person_id` has no FK (not found by the brief) | **Confirmed — accepted by design** |

---

## C1 — Prove the spending guard is atomic

**Original hypothesis.** `gating.py` reads monthly spend and request counts,
returns `ALLOW`, and records cost only *after* the run completes; concurrent
users near the cap all observe the old spend and all admit. Separately,
`person_gate.py` counts then inserts in two statements, admitting more MCP
calls than the window permits.

**Status: CONFIRMED — mitigated.** The race was real in both places, and the
underlying problem was worse than described (see X1).

**Supporting evidence (pre-fix).**
- `gating.py:65-66` @ `c9466d0` — budget was `select coalesce(sum(cost_usd), 0) from run_traces where created_at >= date_trunc('month', now())`: a pure read, with the write happening later and elsewhere.
- `person_gate.py:53-57` @ `c9466d0` — `fetchrow(_COUNT_SQL)` then a separate `insert into mcp_tool_calls`, on pooled connections, with no lock between them.

**Fix.** A `budget_ledger` reservation table. Admission now runs inside one
transaction that takes `pg_advisory_xact_lock` *before* reading, then inserts a
`reserved` row; the run settles it with actual cost afterwards. The budget sum
counts settled rows plus still-live reservations. The person gate does the same
under a per-person lock keyed on `hashtext(person_id)`.
- `agent/gating.py:114-153` (lock → read → decide → reserve, all in one tx; `except` → `UNAVAILABLE`, i.e. fail closed)
- `agent/ledger.py:19-33` (`LOCK_CLASS`, `PERSON_LOCK_CLASS`, `settle`)
- `mcpserver/person_gate.py:37-56` (`admit`: lock, count, insert)
- `supabase/migrations/20260727000000_budget_ledger.sql`

**Files changed.** `src/gw2mcp/agent/gating.py`, `src/gw2mcp/agent/ledger.py`
(new), `src/gw2mcp/agent/adapters/discord_bot.py`,
`src/gw2mcp/mcpserver/person_gate.py`, `src/gw2mcp/auth/persons.py`,
`src/gw2mcp/common/settings.py`,
`supabase/migrations/20260727000000_budget_ledger.sql` (new),
`tests/test_gating.py`, `tests/test_ledger.py`, `tests/test_person_gate.py`,
`tests/test_persons.py`, `tests/test_discord_bot.py`,
`tests/test_admission_integration.py` (new).

**Verification performed.** Unit tests pin that ALLOW inserts exactly one
reservation, that a denial inserts none, and that the advisory lock is taken
before the read. Real-Postgres concurrency tests race 20 distinct users against
a $1.00 cap and 50 concurrent calls from one person against a limit of 10.
`test_one_person_cannot_race_mcp_tool_limit` **executes and passes today**;
the three budget tests skip pending the migration (see §Verification). The
race test was **empirically proven to fail against the pre-fix implementation**
before the fix landed (ledger, Task 4).

**Residual risk.** R7 (overshoot bounded by one `budget_reserve_usd`
under-estimate per concurrent run; crashed reservations self-release after
`budget_reservation_ttl_s` — that expiry *is* the reconciliation policy),
R8 (no `lock_timeout`; a hung admission tx blocks admissions — fails hung, not
open), R1 (REPL ungated). Details in `docs/threat-model.md`.

---

## C2 — Make revocation match the user promise

**Original hypothesis.** `unlink_discord()` deletes only the Discord identity
row — not the GW2 key, the person, WorkOS sessions, or caches — while
`README.md:85` described `/unlink` as revoking authorization.

**Status: CONFIRMED — mitigated.** The *code* was honest; the *documentation
and UI copy* overclaimed. Fixed by making the copy accurate **and** adding a
real deletion path, rather than silently turning `/unlink` into deletion.

**Supporting evidence.** `README.md:85` @ `c9466d0` claimed revocation;
`auth/persons.py:88` (`unlink_discord`) deletes the identity row only.

**Fix.**
- `/unlink` stays disconnect-only, with corrected copy in `README.md`, the
  command description, and `discord_render.UNLINK_DONE`.
- New `auth/persons.py:128` `delete_person_data()` — one transaction:
  anonymize traces in place (`person_id`/`user_id`/`guild_id` nulled, question
  replaced; `cost_usd` deliberately survives so the audit record's historical
  cost/latency aggregates stay intact — see X4), delete `mcp_tool_calls`,
  delete the person last so identities cascade. Idempotent.
- Confirmed two-step delete flow at `POST /account/delete`
  (`mcpserver/account_routes.py:345-395`), same guards as `/account/key`
  (origin, session, CSRF `jti` match), plus `invalidate_person` and session
  cookie deletion.
- Deletion also anonymizes **pre-link traces** by the linked Discord
  `external_id` (`auth/persons.py:150-158`), found in review.

**Files changed.** `src/gw2mcp/auth/persons.py`,
`src/gw2mcp/mcpserver/account_routes.py`,
`src/gw2mcp/agent/adapters/discord_bot.py`,
`src/gw2mcp/agent/adapters/discord_render.py`, `README.md`,
`docs/data-retention.md`, `tests/test_persons.py`,
`tests/test_account_routes.py`.

**Verification performed.** Stateful fake-pool tests assert the exact
post-unlink state (identity gone; person + key intact; second unlink returns
`False`; user B's unlink never touches user A). Delete-flow tests cover the
confirmation page, the confirmed delete, cache invalidation, cookie deletion,
bad origin / missing session / CSRF mismatch, idempotency, and cross-person
isolation. The idempotency test was **mutation-verified** (it fails if
`get_or_create` recreates the person).

**Residual risk.** R3 (WorkOS AuthKit sessions are not server-revocable — we
clear our cookie and destroy the record; the IdP session persists), R2
(`logs/runs.jsonl` is not reached by deletion), R9 (sibling workers keep
cached private data up to 60s/300s), R10 (traces from never-linked Discord
accounts are unreachable).

**On the confirmation page specifically:** it is **intent friction, not a
security control**, and should not be counted as one. The confirm step can be
replayed within the 30-minute session TTL, and anyone who can POST the
confirmation page can equally POST `confirm=yes` directly — the second step
adds no authorization that the first did not already require. The actual
access control is the layer underneath it (origin check, valid session, CSRF
`jti` bound to that session), which both requests pass through identically.
The page exists so that a deletion is deliberate rather than accidental,
which is a UX property.

---

## C3 — Establish a data-retention and deletion boundary

**Original hypothesis.** `tracelog.py` writes a full dataclass to
`logs/runs.jsonl`; `run_traces` stores the complete question plus stable
identifiers; no retention policy exists; JSONL permissions depend on umask.

**Status: CONFIRMED — mitigated.**

**Supporting evidence.** No retention documentation existed anywhere in the
repo. The only pruning in the entire codebase was a hardcoded 7-day
`delete from mcp_tool_calls` executed **on the request path**
(`person_gate.py:51` @ `c9466d0`).

**Fix.**
- Bounds: questions truncated to `trace_question_max_chars = 2000` and errors
  to `trace_error_max_chars = 500` in the trace copy only (the LLM still gets
  the full question).
- `logs/runs.jsonl` created `0600` via `os.open(..., 0o600)`
  (`agent/tracelog.py:33`) so the mode applies at create time, not post-hoc.
- `common/retention.py` — a scheduled sweeper is now the **only** place pruning
  runs: `run_traces` and JSONL at 90 days, `mcp_tool_calls` at 7 days,
  `cache_entries` on expiry, `budget_ledger` older than the previous month.
  The inline request-path prune was removed.
- `logging.getLogger("discord")` pinned to `INFO` — `discord.py` at `DEBUG`
  logs raw gateway payloads, which included modal values.
- `docs/data-retention.md` documents collection, purpose, retention, access
  boundary, and deletion behavior per store, and states the compliance
  disclaimer explicitly.

**Files changed.** `src/gw2mcp/common/retention.py` (new),
`src/gw2mcp/agent/tracelog.py`, `src/gw2mcp/agent/core.py`,
`src/gw2mcp/common/logging.py`, `src/gw2mcp/common/settings.py`,
`src/gw2mcp/agent/adapters/discord_bot.py`, `src/gw2mcp/mcpserver/deps.py`,
`src/gw2mcp/mcpserver/app.py`, `src/gw2mcp/agent/mcp_client.py`,
`docs/data-retention.md` (new), `README.md`,
`specs/gw2-agentic-ai-spec.md`, `tests/test_retention.py` (new),
`tests/test_tracelog_files.py` (new), `tests/test_agent_core.py`,
`tests/test_mcp_server.py`.

**Verification performed.** POSIX permission test asserts mode `0o600` exactly.
Truncation tests assert a 10,000-char question persists as exactly 2000 chars
in *both* the DB insert args and the JSONL line. Sweeper tests assert the four
DELETEs and parsed counts, JSONL age-out rewriting (keeping unparseable lines,
preserving `0600`), and that `pool=None` returns `{}` without raising.

**Residual risk.** R2 (no per-user JSONL deletion — age-out only), R11
(`eval/results/*.jsonl` outside retention), and: pre-existing `runs.jsonl`
files keep their old permissions, so the operator must `chmod` once
(documented in `docs/data-retention.md`).

### C3-a — REJECTED: "`mcp_tool_calls` stores tool arguments"

**Original hypothesis.** The brief's Challenge 3 required deciding "whether raw
questions **and full tool arguments** are necessary", presupposing that tool
arguments were being stored.

**Status: REJECTED — the claim is false.**

**Supporting evidence.** The table schema
(`supabase/migrations/20260724000000_persons_identities.sql:32-36`) is:

```sql
create table if not exists mcp_tool_calls (
    person_id   uuid not null,
    tool        text not null,
    created_at  timestamptz not null default now()
);
```

There is no arguments column and never was. The insert
(`person_gate.py:52`) writes `(person_id, tool)` — the tool **name** only. No
tool argument has ever been persisted by this table.

**Two things the review found while disproving it**, both of which mattered:

1. That table's comment (`:30-31`, "Rows older than 7 days are pruned
   opportunistically") described the repo's **only** retention mechanism —
   a hardcoded 7-day prune running inline on the request path. Confirming the
   claim false is what surfaced it. It has been moved into the sweeper
   (`common/retention.py:19-20`), so pruning no longer competes with request
   latency and no longer depends on traffic arriving to happen at all.
2. A 128-char bound now applies to the tool **name** before any DB write
   (`person_gate.py:76`), backed by a `CHECK` constraint — so the one field
   that *is* stored is bounded.

**Residual risk.** None from this claim. A DB write no longer happens on an
unbounded attacker-controlled string.

---

## C4 — Encode database isolation in migrations

**Original hypothesis.** `config.toml` exposes `public` through the Data API;
all app tables live in `public`; no migration enables RLS or revokes Data API
roles; the current absence of `anon`/`authenticated` grants depends on platform
defaults, so a legacy or differently-configured project would expose personal
identities, traces, and encrypted credentials through PostgREST.

**Status: CONFIRMED — mitigated.**

**Supporting evidence.** `grep` across `supabase/migrations/*.sql` @ `c9466d0`
returned zero occurrences of `row level security`, `policy`, `grant`, or
`revoke`. Isolation rested entirely on Supabase's current defaults.

**Fix.** `supabase/migrations/20260727010000_harden_privileges.sql`:
least-privilege `gw2mcp_app` role; RLS enabled on all nine application tables
with a permissive policy **only** for `gw2mcp_app`; `anon`/`authenticated`
revoked from all tables, from schema `USAGE`, and from default privileges;
`CREATE` revoked from `PUBLIC`; length `CHECK` constraints as defense in depth
(with a preceding truncating `UPDATE` so they validate on existing rows).

**Files changed.**
`supabase/migrations/20260727010000_harden_privileges.sql` (new),
`tests/test_db_privileges_integration.py` (new).

**Verification performed.** Five integration tests query `pg_class`,
`pg_namespace`, `pg_policy`, `has_table_privilege`, and
`has_schema_privilege` to prove `anon`/`authenticated` have no table access
**and** no schema `USAGE`, that RLS is on with the runtime policy present, that
no `public` table drifts without RLS, and that `gw2mcp_app` has DML but not
`rolsuper`/`rolbypassrls`/schema `CREATE`. **These currently skip pending
migration apply** (see §Verification and §Handoff).

A **review catch worth recording**: the first version of this migration's
schema-`USAGE` revoke was a **silent no-op** — revoking from `anon` left the
grant to `PUBLIC` intact, so both roles kept access. The reviewer also proved
the originally-planned table-privilege-only assertions would have **passed
anyway**, hiding the gap. Both the revoke (`d9631ca`) and the assertions were
corrected, and the fix was proven effective in a rolled-back dry run.

**Residual risk.** R5 — `service_role` retains `USAGE` + `TRUNCATE`/`MAINTAIN`
+ `BYPASSRLS` on all tables. The migration deliberately does not touch it
because Supabase tooling depends on it. Mitigation: treat the service key as a
production secret; prefer disabling the Data API entirely. Also: the nine-table
list is hardcoded (drift risk, partly covered by the no-RLS-drift test), and
schema `GRANT`/`REVOKE` assume `postgres` owns the database (portability caveat
documented in `docs/deployment.md` §5).

---

## C5 — Remove runtime superuser dependence

**Original hypothesis.** `Settings.database_url` defaults to the local
`postgres` superuser DSN — fine locally, unsafe as a production pattern; a
compromised dependency or future SQL injection would inherit schema, role, and
policy control.

**Status: CONFIRMED — mitigated.**

**Supporting evidence.** `common/settings.py:49` —
`database_url: str = "postgresql://postgres:postgres@127.0.0.1:54322/postgres"`.
The default runtime DSN connects as `postgres`, and nothing in the codebase
distinguished a development connection from a production one: there was no
`app_env`, no privilege check at pool creation, and no separate migration
credential. Any deployment that did not override `DATABASE_URL` ran the
application with full schema, role, and policy control.

**Fix.** The `gw2mcp_app` role (C4's migration) plus a production startup
guard: `create_pool(..., forbid_privileged=True)` runs
`select rolsuper or rolbypassrls or rolcreaterole from pg_roles where rolname = current_user`
and, if true, closes the pool and raises a `RuntimeError` naming `gw2mcp_app`.
Threaded through `LazyPool` and all three call sites, driven by
`app_env == "production"`. Local dev is unchanged (`APP_ENV=dev` runs no
privilege query at all). `docs/deployment.md` documents credential separation.

**Files changed.** `src/gw2mcp/common/db.py`,
`src/gw2mcp/common/settings.py`, `src/gw2mcp/mcpserver/deps.py`,
`src/gw2mcp/agent/core.py`, `src/gw2mcp/agent/adapters/discord_bot.py`,
`docs/deployment.md` (new), `.env.example`, `README.md`,
`tests/test_db.py`.

**Verification performed.** Unit tests monkeypatch `asyncpg.create_pool`:
`forbid_privileged=True` against a privileged role raises `RuntimeError`
mentioning `gw2mcp_app` **and** awaits the pool's `close`; with
`forbid_privileged=False` no privilege query is issued at all. The integration
test asserts `gw2mcp_app` has DML on every table but not `rolsuper`,
`rolbypassrls`, or schema `CREATE`.

**Residual risk.** `gw2mcp_app` **has no password set** — the operator must run
`alter role gw2mcp_app password '...'` before production use. The guard is a
startup check, not an enforcement boundary: it can be bypassed by not setting
`APP_ENV=production`. `LazyPool` swallows pool-creation errors into a retry
loop (which keeps production fail-closed since gates deny while the pool is
absent), with an explicit `logger.error` so the misconfiguration is loud.

---

## C6 — Treat Discord as a third-party secret boundary

**Original hypothesis.** `/setkey` sends the raw GW2 key through a Discord
modal; `handle_setkey_submit()` encrypts and stores **any non-empty input**
without validating it, while the browser `/account` flow validates against
`/v2/tokeninfo` first.

**Status: CONFIRMED — mitigated by retiring the path.**

**Supporting evidence.** `discord_bot.py:211-235` @ `c9466d0` —
`handle_setkey_submit` strips the input, treats empty as "clear", and otherwise
encrypts and stores it. No length bound, no format check, no `/v2/tokeninfo`
call. Meanwhile `/account` did validate.

**Fix.** `/setkey` was **retired** rather than patched (the brief's preferred
option). The command now replies ephemerally with the `/account` URL and states
plainly that keys are validated and encrypted there and that **Discord never
processes them**. The modal, `handle_setkey_submit`, and
`_invalidate_inprocess_account_cache` were deleted — which also removes the
cross-process cache-invalidation gap that path carried. `discord.py` logging is
pinned to `INFO` so no modal value could reach logs even historically.

**Files changed.** `src/gw2mcp/agent/adapters/discord_bot.py`,
`src/gw2mcp/agent/adapters/discord_render.py`,
`src/gw2mcp/mcpserver/gw2account_tools.py`, `README.md`,
`tests/test_discord_bot.py`, `tests/test_discord_render.py`,
`tests/test_gw2account_tools.py`.

**Verification performed.** Tests assert `/setkey` with `public_base_url` set
replies with a message containing `/account` and "Discord never processes";
without it, `LINK_NOT_CONFIGURED`; and that `handle_setkey_submit` no longer
exists. A review pass caught that `gw2account_tools`' fallback guidance still
named `/setkey` (fixed in `ea8d43e`) — retiring a path means retiring every
pointer to it.

**Residual risk.** Stored keys from the old path keep working (deliberate — no
user is locked out); they can be managed or removed on `/account`. The "Key
rejected" copy is duplicated verbatim in two places, so drift could
re-introduce a validity oracle.

### C6-a — REJECTED: "`/setkey` copy claimed end-to-end encryption"

**Original hypothesis.** The brief instructed: "Do not describe Discord
transport as end-to-end encrypted unless that can be proved from authoritative
Discord documentation."

**Status: REJECTED — no such claim existed anywhere in the repository.**

**Supporting evidence.** Searching `c9466d0` for end-to-end / E2E claims
returns nothing. The full set of relevant strings was:

- `README.md:84` — "Optionally, `/setkey` opens a modal to **securely** store an encrypted GW2 API key."
- `discord_render.py:246` — `SETKEY_SAVED = "GW2 API key saved **(encrypted)**. ..."`
- `discord_render.py:258` — `"GW2 API key: stored (encrypted)"`

**The real defect was different, and both halves of it mattered.** The wording
was unqualified rather than untrue: "encrypted" was accurate about encryption
**at rest** (Fernet), but sat next to an unvalidated write and said nothing
about Discord processing the value in transit. A user reading "securely" and
"(encrypted)" on a modal could reasonably infer the key never left their client
— which was false. So the finding is not "a false E2E claim" but "ambiguous
copy that invited a false inference, **plus** no validation before durable
storage". Both were fixed together by retiring the path (C6) rather than by
rewording it.

**Residual risk.** None from this claim. The replacement copy states the
transport fact affirmatively rather than leaving it to inference.

---

## C7 — Bound untrusted inputs and resource consumption

**Original hypothesis.** Externally influenced strings and collections —
Discord questions, MCP tool arguments, browser forms and cookies, OAuth state,
wiki titles, GW2 character names, cache keys, identity fields — lack defensible
maximums; no request-body limit exists; model-generated tool batches are
unbounded.

**Status: CONFIRMED — mitigated.**

**Fix and evidence (post-fix).**

| Surface | Bound | Location |
|---|---|---|
| Discord question | 1–500 chars, gateway-enforced | `discord_bot.py:260` (`app_commands.Range[str, 1, 500]`) |
| Wiki query / title | 300 | `wiki_tools.py:17,36` |
| GW2 name search | 100 | `gw2api_tools.py:15,34` |
| Character name / filter | 50 / 100 | `gw2account_tools.py:37-38` |
| MCP tool name | 128, before any DB write | `person_gate.py:76` |
| Signed token | 4096, before HMAC work | `auth/linktoken.py:40` |
| OAuth `code` | 2048 | `account_routes.py:243`, `link_routes.py` |
| Submitted GW2 key | 100 | `account_routes.py:317` |
| HTTP body | 256 KiB → 413 | `mcpserver/bodylimit.py`, wired at `__main__.py:38` |
| Tool calls per round | 8 | `agent/core.py:222-231`, `toolcall.py:77` |
| `LIKE` metacharacters | escaped | `nameindex.escape_like` |
| Trace question / error | 2000 / 500 | `agent/core.py` |
| DB-level | `CHECK` constraints | `20260727010000_harden_privileges.sql` (created, pending migration apply — see §Handoff) |

Bounds are checked **before** any upstream HTTP or DB work, and errors are
generic — attacker-controlled values are never reflected into responses or
logs. Over-budget tool calls still receive an `is_error` result each, so
provider history stays consistent. `MAX_QUERY_CHARS = 300`
(`wiki_tools.py:17`) also closes a pre-existing btree-overflow path: it
bounds the wiki query/title *before* it becomes the `cache_entries` cache
key (`wiki_client.py:96,124`), so the key can no longer exceed
`cache_entries`' index row limit. `escape_like` is unrelated to this control
— it is used only for `nameindex`/`poi_index` `LIKE` patterns, never touches
`cache_entries`, and escaping *lengthens* input, so it could not be what
bounds anything.

**Files changed.** `src/gw2mcp/mcpserver/bodylimit.py` (new),
`src/gw2mcp/mcpserver/__main__.py`, `wiki_tools.py`, `gw2api_tools.py`,
`gw2account_tools.py`, `nameindex.py`, `poi_index.py`, `account_routes.py`,
`link_routes.py`, `src/gw2mcp/auth/linktoken.py`, `src/gw2mcp/agent/core.py`,
`src/gw2mcp/agent/toolcall.py`,
`src/gw2mcp/agent/adapters/discord_bot.py`,
`src/gw2mcp/common/settings.py`, `docs/deployment.md`, plus
`tests/test_bodylimit.py` (new) and eight existing test modules.

**Verification performed.** Boundary and just-over-boundary tests for every
bound; Unicode codepoint tests (emoji-padded, using `char_length` semantics);
assertions that no HTTP/DB call occurs on rejection (fake clients assert
not-called); `verify_token` monkeypatches `hmac.compare_digest` to fail the
test if it is reached; body-limit tests cover declared `content-length`,
malformed `content-length`, and chunked bodies crossing the cap mid-stream.
Both Task 19 changes were **independently mutation-verified** in-commit.

**Residual risk.** R6 — the MCP SDK registers a session and background task
*before* middleware sees the body, and `fastmcp` sets no `session_idle_timeout`,
so oversized-body attempts orphan sessions that never expire; unauthenticated
when `MCP_AUTH_ENABLED` is unset. Not fixable in our code. Mitigation:
reverse-proxy `client_max_body_size 256k` stops oversized bodies at the edge,
plus the default `127.0.0.1` bind and enabling MCP auth. Also: real
uvicorn/h11 chunked-buffering behavior was only probed in-process, never
against a live uvicorn.

**Telemetry side effect of the round cap (deliberate, worth knowing).** Because
every over-budget tool call still receives an `is_error` result to keep
provider history valid, those synthetic results are counted alongside real
ones: `run_traces.tool_call_count` now **conflates actually-dispatched tool
calls with calls that were skipped for exceeding the per-round cap**. Nothing
in admission, rate limiting, or budget enforcement reads that column, so
there is no security or cost consequence. It matters only if
`tool_call_count` is ever used as an operational metric — a dashboard built
on it would overstate real tool usage for any run that hit the cap. Noted
here because X4's rationale for preserving `run_traces` is precisely that it
is the audit record.

---

## Additional findings — not in the challenge brief

These were found by verification while checking the brief's claims. The brief
did not identify any of them; two were more severe than what it did identify.

### X1 — Cost accounting failed **OPEN**

**Status: CONFIRMED — mitigated.** The most severe finding in this pass.

The pre-fix budget was `sum(run_traces.cost_usd)` (`gating.py:65-66` @
`c9466d0`), and `run_traces` rows are written by
`tracelog.persist_run_trace`, which **swallows insert failures**
(`agent/tracelog.py:62-64`: `except Exception: logger.exception(...)`, on the
correct rationale that trace persistence must never take down an answer).

Composing those two facts: **a database that could read but not write silently
uncapped spend entirely.** No cost row is written → the monthly sum never grows
→ every subsequent request is admitted, indefinitely. The brief alleged a
bounded overshoot from a check/use race; the actual behavior was an unbounded
failure mode reachable from a partial DB outage, with no error surfaced to
anyone.

**Fix.** Admission now requires a successful **write** — the `budget_ledger`
`INSERT` inside the admission transaction (`gating.py:138-145`). A write-failing
database now fails **closed**: no insert, no admission. The `except` arm returns
`UNAVAILABLE` (`:152-153`). `tracelog`'s swallow remains, correctly — it is no
longer load-bearing for the budget.

**Verification.** A dedicated fail-closed-write test (added after review round 1
flagged it as untested) asserts that a connection which raises on `execute`
produces `UNAVAILABLE`, not `ALLOW`.

### X2 — The REPL bypassed the gate entirely

**Status: CONFIRMED — accepted (documented as an operator exemption).**

`agent/adapters/repl.py:43` calls `core.ask(question)` directly — no
`AdmissionGate`, no rate limit, no per-user accounting. The brief's Challenge 1
examined Discord and MCP admission and did not mention the third adapter.

**Disposition: accepted, not fixed** (user-approved). The REPL is an
operator-only local tool with no network listener; reaching it requires shell
access, at which point the environment secrets are already exposed. Its spend
*does* settle into the same `budget_ledger` and consumes the same monthly
budget. Documented as residual risk **R1**.

### X3 — The person gate ran an unbounded `persons` upsert **before** its rate check

**Status: CONFIRMED — mitigated.**

`person_gate.py:48` @ `c9466d0` called
`persons.get_or_create_by_workos_id(pool, sub)` — a write — **before** the
rate-limit count at `:53-54`. Every request from an authenticated caller
therefore performed a `persons` upsert regardless of whether it would be
rate-limited, so the rate limiter did not actually protect the table it ran
against: a caller could drive unbounded write load through the exact path meant
to bound them. The `sub` value driving the upsert was itself unbounded.

**Fix.** A `SELECT`-only `persons.get_by_workos_id` (`auth/persons.py:48`) now
resolves the person first; the write-y `get_or_create` runs **only** on the
genuine first call for a given subject (`person_gate.py:78-80`). The tool-name
bound (`:76`) is checked before either. A test asserts no `insert into persons`
runs when the person already exists.

### X4 — `run_traces.person_id` has no foreign key: deletes orphan rather than cascade

**Status: CONFIRMED — accepted by design, with a compensating control.**

`run_traces.person_id` is a plain `uuid` column
(`20260724000000_persons_identities.sql:27`), as is
`mcp_tool_calls.person_id` (`:33`). Only `identities.person_id` has a real FK
with `on delete cascade` (`:20`). Deleting a person therefore leaves trace rows
pointing at a `person_id` that no longer exists.

**Disposition: accepted — the absence is correct, but it moves a guarantee from
the database into application code.** `run_traces` is the **audit and
observability record**: it is what cost, latency, timeout, and round-cap
analysis is run over. A cascade would delete those rows outright and silently
distort historical aggregates — a month's cost and latency figures would
quietly change whenever an unrelated user deleted their account, with no
indication that anything had been removed. Anonymizing in place
(`auth/persons.py:150-158`) satisfies erasure — every identifier is nulled and
the question text is replaced — while leaving the aggregate history intact.

**Budget enforcement is unaffected either way, and an earlier draft of this
report got that wrong.** The monthly cap sums `budget_ledger`
(`agent/gating.py:75`), which has columns
`(reservation_id, amount_usd, state, created_at, updated_at)` — **no
`person_id` and no foreign key to `persons` or `run_traces`**. The only
`run_traces` → `budget_ledger` flow is the one-time backfill executed at
migration-apply time. A cascade on `run_traces.person_id` therefore could not
touch `budget_ledger` and could not reset anyone's budget. That "budget reset"
argument was true of the *pre-C1* design, when the cap was
`sum(run_traces.cost_usd)`; the C1 ledger fix removed it. The design decision
stands on the audit-record reasoning above, not on budget enforcement.

The real risk is that this correctness now depends entirely on
`delete_person_data` doing the right thing, with no database constraint to
catch a future code path that forgets. Compensating control: the deletion tests
assert both halves — that identifiers are nulled **and** that `cost_usd` rows
survive. Recorded as residual risk **R12**.

---

## Verification

All commands were run in the worktree at
`.claude/worktrees/security-hardening` on branch `worktree-security-hardening`
at commit `abf7c7d`, on macOS (darwin 27.0.0), Python 3.12.12, ruff 0.15.22,
pip-audit 2.10.1, Supabase CLI 2.109.1.

### 1. Unit / full suite

```
$ uv run pytest -q
410 passed, 8 skipped, 1 warning in 3.90s
```

The one warning is third-party and unrelated:
`discord/player.py:30: DeprecationWarning: 'audioop' is deprecated and slated
for removal in Python 3.13`.

### 2. Integration suite (local Supabase running on 127.0.0.1:54322)

```
$ uv run pytest -q -m integration
1 passed, 8 skipped, 409 deselected, 1 warning in 1.49s

$ uv run pytest -q -m integration -rs
SKIPPED [3] tests/test_admission_integration.py:44: migration for budget_ledger not applied
SKIPPED [5] tests/test_db_privileges_integration.py:82: migration 20260727010000_harden_privileges not applied
1 passed, 8 skipped, 409 deselected, 1 warning in 1.05s
```

**This is an incomplete result and must not be read as a pass.** Local
Supabase *is* running — the one test that executed
(`test_one_person_cannot_race_mcp_tool_limit`) connected to it and passed
against real Postgres. The other eight skip because **the two new migrations
have not been applied**; the tests detect this via the migration ledger and
skip rather than fail. Per the plan's standing constraint, migrations are
applied by the **user**, never by the implementing agent. See §Handoff.

The eight pending tests are:

- `test_admission_integration.py`: `test_concurrent_users_cannot_blow_monthly_budget`, `test_cancelled_run_reservation_expires`, `test_settle_records_actual_cost_on_ledger_row`
- `test_db_privileges_integration.py`: `test_data_api_roles_have_no_table_access`, `test_data_api_roles_have_no_schema_usage`, `test_rls_enabled_everywhere_and_app_role_policied`, `test_no_rls_drift_across_all_public_tables`, `test_runtime_role_can_do_dml_and_nothing_more`

### 3. Lint

```
$ uv run ruff check src tests eval
All checks passed!
```

### 4. Dependency audit

```
$ uvx pip-audit --path .venv/lib/python3.12/site-packages
No known vulnerabilities found
Name   Skip Reason
------ ---------------------------------------------------------------------
gw2mcp Dependency not found on PyPI and could not be audited: gw2mcp (0.1.0)
```

**Result: no known vulnerabilities** in any third-party dependency. The single
skip is the local project itself (`gw2mcp 0.1.0`), which is not published to
PyPI and therefore has no advisory data to check — expected, and not a
suppressed finding.

### 5. Database advisors — NOT RUN

`supabase db advisors --local --type security|performance` was **not run**. It
would report against the current, un-migrated database and produce a misleading
result. It belongs after the migrations are applied — see §Handoff.

---

## Handoff — what the USER must run to finish verification

None of the following were run by the implementing agent: per the plan's
standing constraint, migrations and Supabase CLI state changes belong to the
user. Run these in order, from the worktree.

**1. Apply the migrations.** Both, in this order — `20260727000000_budget_ledger`
then `20260727010000_harden_privileges`. `supabase migration up` applies them in
order automatically; applying `010000` alone will fail.

```sh
supabase migration up
```

> The dev DB's `schema_migrations` currently stops at `20260724000000`, so
> *both* new migrations are pending.

**2. Re-run the integration suite.** The eight skipping tests will then execute.

```sh
uv run pytest -q -m integration
```

Expect 9 passed, 0 skipped. Anything else is a real failure — investigate
before deploying.

> This step **wipes the `budget_ledger` backfill** that step 1's migration
> just created: `test_admission_integration.py`'s setup/teardown runs
> `delete from budget_ledger` blanket-clearing the table before and after
> each test. Harmless on a dev database with no real spend history to
> preserve, but do not treat a populated `budget_ledger` as still intact
> after running this suite.

**3. Run the Supabase advisors** (check `supabase db advisors --help` first;
syntax moves between CLI versions):

```sh
supabase db advisors --local --type security
supabase db advisors --local --type performance
```

Enabling RLS on nine tables is exactly the change these advisors comment on, so
expect output — read it rather than assuming silence.

**4. Verify the fresh-rebuild path.** Migrations must be correct on a database
built from empty, not only as an upgrade over an existing one:

```sh
supabase db reset          # destructive: rebuilds local DB from migrations
uv run pytest -q -m integration
```

Expect the same 9 passed. This is the acceptance test for
`create table if not exists` + `add constraint` ordering and for the
`budget_ledger` backfill against an empty `run_traces`.

**5. Before any production use — set the runtime role's password.** The
`gw2mcp_app` role is created with `login` but **no password**, so it cannot
authenticate:

```sql
alter role gw2mcp_app password '<strong-password>';
```

Then point production `DATABASE_URL` at `gw2mcp_app` (not `postgres`) and set
`APP_ENV=production` to arm the superuser guard. See `docs/deployment.md`.

**6. Operator smoke test.** Every body-limit probe in the test suite runs the
ASGI app in-process (`httpx.AsyncClient(transport=ASGITransport(...))` or
equivalent) — none of them exercise the real network stack. Before relying on
the 256 KiB body cap in production, **send one oversized POST through the
actual running `uvicorn` server** (not in-process) and confirm it is rejected
with `413` rather than being buffered, timed out, or accepted. This closes the
gap noted in C7's residual risk: "real uvicorn/h11 chunked-buffering behavior
was only probed in-process, never against a live uvicorn."

### Two cautions

- **Do not re-run a migration manually against a live database.** The
  `budget_ledger` backfill would double-count if the same migration were applied
  twice post-cutover. Supabase applies each migration once; `db reset` rebuilds
  from an empty `run_traces`, which is safe.
- **`db reset` is destructive.** It drops local data. Only run it against the
  local development database.
