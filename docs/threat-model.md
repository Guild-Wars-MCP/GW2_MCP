# Threat Model

Scope: the `gw2mcp` application as it stands after the 2026-07-27 security
hardening pass (`docs/superpowers/plans/2026-07-27-security-hardening.md`).
Findings and their disposition are in
[`docs/security-findings-2026-07-27.md`](security-findings-2026-07-27.md).

This is an alpha-stage hobby project run by a single operator. **No GDPR,
CCPA, SOC 2, or HIPAA compliance is claimed** — see
[Compliance disclaimer](#compliance-disclaimer).

---

## 1. System overview

Three entry points share one Postgres database and one codebase:

| Entry point | Process | Auth | Reached by |
|---|---|---|---|
| Discord bot (`/gw2`, `/link`, `/unlink`, `/whoami`, `/setkey`) | `agent.adapters.discord_bot` | Discord identity, via gateway | Anyone in a guild the bot joined |
| MCP server (public wiki/API tools + `my_*` account tools) | `mcpserver` (stdio or HTTP) | WorkOS OAuth when `MCP_AUTH_ENABLED=true`; **none** when unset | MCP clients |
| `/account` web pages | Same ASGI app as MCP HTTP | WorkOS AuthKit + signed session cookie | Browsers |
| REPL (`agent.adapters.repl`) | Local process | **None** | Operator only, local shell |

Backing services: Supabase Postgres (direct `asyncpg`, not PostgREST), the
GW2 API, the GW2 wiki, WorkOS AuthKit, and an LLM provider.

---

## 2. Trust boundaries

### B1. Discord ↔ bot

Discord is a **third-party secret boundary**, not a private channel. Everything
a user types into a slash command or modal transits and is processed by
Discord's infrastructure before the bot sees it, and `discord.py` at `DEBUG`
logs raw gateway payloads.

- Crossing data: questions (≤ 500 chars, enforced by `app_commands.Range[str, 1, 500]`,
  `agent/adapters/discord_bot.py:260`), Discord user/guild IDs.
- Controls: `logging.getLogger("discord")` pinned to `INFO` so gateway payloads
  never reach logs (`common/logging.py`); private answers are ephemeral;
  admission gate runs before any LLM spend (`agent/gating.py:114`).
- **No secrets cross this boundary any more.** `/setkey` was retired
  (commit `d40922c`); it now replies with the `/account` URL and states that
  Discord never processes keys. Ephemeral ≠ end-to-end encrypted, and the copy
  no longer implies otherwise.

### B2. Browser ↔ `/account`

The only supported credential-entry path. Untrusted: form bodies, cookies,
OAuth `code`/`state`, `Origin`/`Referer`.

- Controls: WorkOS AuthKit login; signed, purpose-scoped HMAC session cookie;
  session-bound CSRF (`jti` match); `origin_ok` same-origin check; CSP
  `default-src 'none'` + `no-store` (`webutil.page`); HTML escaping; OAuth
  nonce binding; length bounds on `code` (2048, `account_routes.py:243`),
  submitted key (100, `:317`), and any signed token (4096,
  `auth/linktoken.py:40`); GW2 keys validated against `/v2/tokeninfo` before
  storage; global 256 KiB body cap (`mcpserver/bodylimit.py`).
- Note: `Referrer-Policy: no-referrer` makes browsers send `Origin: null` on
  same-origin POSTs — the check is same-origin, not referer-based, for this reason.

### B3. MCP client ↔ HTTP server

- Untrusted: tool arguments, request bodies, transport framing, and — critically
  — any client-supplied `gw2mcp_person_id` in MCP request metadata.
- Controls: spoofed remote `gw2mcp_person_id` is rejected unless
  `trust_caller_identity` is set (in-process transport only); per-person
  admission is atomic under a per-person advisory lock
  (`mcpserver/person_gate.py:37-56`); tool name bounded to 128 chars *before*
  any DB write (`:76`); every string tool argument bounded
  (`wiki_tools.py:17`, `gw2api_tools.py:15`, `gw2account_tools.py:37-38`);
  `LIKE` metacharacters escaped (`nameindex.escape_like`); 256 KiB body cap;
  binds `127.0.0.1` by default (`mcpserver/__main__.py:35`).
- **When `MCP_AUTH_ENABLED` is unset this boundary is unauthenticated** — see
  residual risk R6.

### B4. App ↔ Postgres

The app connects directly as a database role; Supabase's Data API (PostgREST)
is not used by the application at all.

- Controls (migration `20260727010000_harden_privileges.sql`): RLS enabled on
  all nine application tables with a policy only for `gw2mcp_app`; `anon` and
  `authenticated` revoked from all tables *and* from schema `USAGE`; default
  privileges revoked so future tables fail closed; `CREATE` revoked from
  `PUBLIC`; length `CHECK` constraints as defense in depth. Runtime role
  `gw2mcp_app` has DML only — no DDL, no role admin, no `BYPASSRLS`. A
  production startup guard refuses a superuser/`BYPASSRLS`/`CREATEROLE`
  connection (`common/db.py`, `APP_ENV=production`).
- All SQL is parameterized. No `SECURITY DEFINER` functions exist.

### B5. App ↔ external APIs (GW2, wiki, WorkOS, LLM provider)

- Outbound secrets: GW2 API keys ride in `Authorization: Bearer` headers, never
  in URLs (so they cannot land in upstream access logs).
- Responses are untrusted input: private GW2 account responses are cached
  **in memory only** and never written to `cache_entries`; wiki content is
  cached and cited, never executed.
- Availability: fail-closed — when Postgres or auth is unavailable, admission
  denies rather than admits.

---

## 3. Protected assets

| Asset | Where it lives | Why it matters |
|---|---|---|
| **GW2 API keys (Fernet ciphertext)** | `persons.gw2_key_ciphertext` | Read access to a player's inventory, wallet, characters, and purchase history |
| **The Fernet key itself** | `GW2_KEY_ENCRYPTION_KEY` env var | Single secret that decrypts *every* stored GW2 key |
| **WorkOS / Discord identifiers** | `persons.workos_user_id`, `identities.external_id` | Links a real-world account to stored data and history |
| **Question history** | `run_traces.question`, `logs/runs.jsonl` | Users may type personal information into free-text questions |
| **The monthly LLM budget** | `budget_ledger` | Real money; the hard cap is the only thing between abuse and an unbounded bill |
| **Signing key** | `LINK_SIGNING_KEY` | Forging it yields session cookies, CSRF tokens, and link tokens |
| **Service availability** | — | Rate limits and body caps protect a single-operator deployment |

---

## 4. Likely attackers

| # | Attacker | Capability | Goal | Primary controls |
|---|---|---|---|---|
| A1 | **Discord spammer** | Any member of a guild the bot is in | Burn the monthly budget; DoS the bot | Per-user/per-guild rate limits + atomic budget reservation under a global advisory lock; 500-char question bound; per-round tool-call cap (8) |
| A2 | **Authenticated MCP abuser** | Valid WorkOS identity, many concurrent tool calls | Exceed the per-person tool-call limit; exhaust upstream quota | Per-person advisory-locked count+insert (no check/use race); bounded tool arguments; bounded body |
| A3 | **Curious Data API caller** | `anon`/`authenticated` PostgREST key, e.g. a leaked publishable key | Read `persons`, `identities`, `run_traces` over HTTP | RLS + explicit revokes + schema `USAGE` revoke + default-privilege revokes; recommendation to disable the Data API entirely |
| A4 | **Compromised dependency** | Arbitrary code in the app process | Escalate to schema/role control; read all data | Least-privilege `gw2mcp_app` role; production superuser guard; `pip-audit` in the verification suite |
| A5 | **Holder of the Supabase service key** | `service_role` credentials | Read/truncate everything | **Largely unmitigated — see R5.** Treat the service key as a production secret |
| A6 | **Unauthenticated network peer** | Can reach the HTTP port | Read private tools; exhaust memory/sessions | Default `127.0.0.1` bind; `MCP_AUTH_ENABLED`; body cap; documented reverse proxy — see R6 |
| A7 | **A user exercising deletion rights** | Own account | Expects "delete" to mean *gone* | `/account` delete flow; but see R2, R3, R9, R10 for what it does not reach |

---

## 5. Accepted residual risks

Each of these is a **known, deliberate** gap. Ordered roughly by exposure.

### R1. The REPL adapter is ungated by design

`agent/adapters/repl.py:43` calls `core.ask()` directly — no `AdmissionGate`,
no rate limit, no per-user accounting. Spend from the REPL **does** settle into
the same `budget_ledger` and therefore consumes the same monthly budget as
Discord traffic, but nothing stops the operator from exhausting it.

*Mitigation:* the REPL is an operator-only local tool with no network listener;
reaching it already requires shell access to the host, at which point the
attacker has the environment secrets anyway. *Why accepted:* gating a
local debugging shell adds friction without changing the attacker's reachable
capability set.

### R2. `logs/runs.jsonl` has no per-user deletion

The retention sweeper ages JSONL lines out at 90 days
(`common/retention.py:47`), and that is the **only** deletion mechanism for
that file. `/account` delete does **not** reach it: the flow deletes and
anonymizes database rows, but a user's questions remain in the local JSONL for
up to 90 days after they delete their account.

*Mitigation:* the file is created `0600` (owner-only,
`agent/tracelog.py:33`), lives on the operator's host only, is never exposed
by any route, and questions in it are truncated to 2000 chars. *Why accepted:*
rewriting an append-only operational log on a user request is a
consistency/availability hazard disproportionate to a 90-day tail on a
single-operator deployment. It is disclosed in `docs/data-retention.md`.

### R3. WorkOS AuthKit sessions are not server-revocable from `/account` delete

Deletion clears our signed session cookie and destroys the `persons` record it
pointed at, but the **identity-provider session at WorkOS persists**. A user
who deletes their data and returns to `/account` may be silently re-authenticated
by AuthKit — creating a fresh, empty account rather than being asked to log in.

*Mitigation:* the fresh account is genuinely empty (no key, no links, no
history), so the persisting IdP session grants access to nothing that survived
deletion. *Why accepted:* server-side AuthKit session revocation is a WorkOS
API surface this alpha does not integrate; the failure mode is a confusing UX,
not data exposure.

### R4. The Fernet key is a single app-wide secret; no KMS or envelope encryption

One `GW2_KEY_ENCRYPTION_KEY` (`common/settings.py:93`) encrypts every stored
GW2 API key. There is no per-record data key, no envelope encryption, no KMS,
and no key-rotation procedure. Compromise of that one environment variable plus
a database read compromises **every** stored key at once.

Decrypt failure is treated as **"no key stored"** (`auth/crypto.py:21-26`): the
request continues without account data and the incident is logged loudly. This
is deliberate — a rotated or corrupted key degrades to "account tools
unavailable" rather than crashing every request — but it means a silent key
mismatch presents as data loss, not as an error.

*Mitigation:* the ciphertext is useless without the env var; the env var is not
in the database, not in logs, and not in traces. *Why accepted:* KMS
integration is out of scope for a single-operator alpha.

### R5. `service_role` retains `USAGE` + `TRUNCATE`/`MAINTAIN` + `BYPASSRLS` on all tables

The hardening migration **deliberately does not touch `service_role`** —
Supabase's own tooling (Studio, CLI, managed features) depends on it. Verified
against a live local instance: `service_role` keeps `rolbypassrls = true` plus
schema `USAGE` and the `Dxtm` (TRUNCATE/REFERENCES/TRIGGER/MAINTAIN) ACL
letters on every application table. Because `BYPASSRLS` roles never consult
policies, **anyone holding the Supabase service key can `TRUNCATE` every
application table** over a direct connection. This is a live capability, not a
hypothetical.

*Mitigation:* treat the service key as a production secret with the same care
as the database password; **prefer disabling the Data API entirely**
(`[api] enabled = false`, `docs/deployment.md` §3) — this app never uses
PostgREST, and not distributing the service key is the strongest control
available. *Why accepted:* revoking from `service_role` risks breaking the
Supabase stack the deployment depends on.

### R6. Oversized MCP requests can orphan sessions; the endpoint is unauthenticated by default

Two compounding dependency-level facts:

1. The MCP SDK's `streamable_http_manager` creates a session **and a background
   task** in `_server_instances` *before* any ASGI middleware sees the request
   body (`streamable_http_manager.py:264-334`).
2. `fastmcp` builds that session manager with **no `session_idle_timeout`**
   (`http.py:658-663`).

Together: an oversized-body attempt leaves an orphaned session that never
expires. Our `BodyLimitMiddleware` correctly returns 413 and memory stays
bounded, but the session record and its task do not go away. This is **not
fixable in our code** — it is dependency internals. It is reachable
unauthenticated whenever `MCP_AUTH_ENABLED` is unset (`common/settings.py:96`,
default `False`).

*Mitigation:* the documented reverse proxy `client_max_body_size 256k`
(`docs/deployment.md` §6) stops oversized bodies **at the edge**, before they
ever reach the SDK; the server binds `127.0.0.1` by default; enable MCP auth
for any exposed deployment. *Why accepted:* the edge control fully addresses
the reachable path in a correctly-deployed configuration.

### R7. Budget overshoot is bounded by one under-estimate per concurrent run

Admission reserves a flat `budget_reserve_usd` (default `$0.25`) rather than the
true cost, which is unknowable in advance. If actual cost exceeds the reserve,
the overshoot is bounded by *(actual − reserve)* per concurrently-admitted run —
not unbounded, because each concurrent run holds its own reservation and the
advisory lock serializes admission.

A crashed or cancelled run never settles; its reservation self-releases after
`budget_reservation_ttl_s` (default 600s), and **that expiry IS the
reconciliation policy** — there is no separate reconciler. The direction of
failure is conservative: an unsettled reservation keeps *blocking* spend until
it expires, never uncapping it.

*Mitigation:* tune `budget_reserve_usd` upward if runs routinely cost more.
*Why accepted:* the cap is a kill-switch, not a billing system; bounded
overshoot is the correct trade for not serializing every run end-to-end.

### R8. No `lock_timeout`/`command_timeout` on the admission transaction

`AdmissionGate.check` acquires a pooled connection and waits on
`pg_advisory_xact_lock` with no timeout (`agent/gating.py:118-127`); the person
gate does the same. A hung admission transaction therefore blocks all
subsequent admissions.

*Mitigation:* this **fails hung, not open** — blocked requests never bypass the
budget or rate limit. The global lock is held only for the duration of one
`fetchrow` + one `INSERT`. *Why accepted:* the failure direction is safe, and a
badly-chosen timeout would convert a rare stall into routine spurious denials.
(Related known ceiling: the global budget lock serializes admission even for
requests that will be rate-limit denied — an accepted alpha scaling limit.)

Because `check()` holds a **pooled connection** for the entire time it waits
on `pg_advisory_xact_lock`, a stalled lock holder does not just stall
admissions — it ties up a connection from the same pool the Discord adapter
uses for everything else. `discord_db_pool_size` defaults to `5`
(`common/settings.py:80`), a small shared pool: `/link`, `/whoami`,
`/unlink`, and trace writes all acquire from it too, so a handful of hung
admission transactions is enough to starve those unrelated commands, not
merely delay new admissions.

### R9. Process-local in-memory account cache

Private GW2 account responses are cached in memory per process
(`gw2_account_ttl_s = 60`, `gw2_tokeninfo_ttl_s = 300`,
`common/settings.py:67-68`). `/account` invalidates the cache in **its own**
process only. In a multi-worker deployment, sibling workers can keep serving
private GW2 data for up to 60s (account data) or 300s (tokeninfo) after a key
change or an account deletion.

*Mitigation:* short TTLs bound the window; the data is never persisted to
`cache_entries`, so it dies with the process. *Why accepted:* a distributed
invalidation bus is disproportionate for an alpha that normally runs one
worker per role.

### R10. Traces from never-linked Discord accounts are unreachable by deletion

`delete_person_data` anonymizes traces by `person_id` **and** by the Discord
`external_id` of identities linked to that person (`auth/persons.py:150-158`),
which covers pre-link traces for accounts the user *did* link. But if a person
used **other** Discord accounts that were never linked, no stored association
exists between those accounts and the person — so those traces cannot be found
and are not anonymized.

*Mitigation:* they age out with the standard 90-day `run_traces` retention.
*Why accepted:* the only alternative is storing more identity linkage than the
product needs, which is worse for privacy than the gap it closes.

### R11. `eval/results/*.jsonl` are operator artifacts outside retention

Evaluation outputs contain questions and model answers and are **not** covered
by the retention sweeper or by any deletion path.

*Mitigation:* they are generated from a curated operator-authored eval set, not
from user traffic, and live only on the operator's host. *Why accepted:* they
are development artifacts, not production telemetry.

### R12. Structural / schema residuals

- **`run_traces.person_id` has no foreign key** (plain `uuid` column,
  `20260724000000_persons_identities.sql:27`; same for
  `mcp_tool_calls.person_id` at `:33`). Deleting a person therefore **orphans**
  rather than cascades, and `delete_person_data` anonymizes those rows in place
  instead. That is the intended design: `run_traces` is the audit and
  observability record, and deleting rows would silently distort historical
  cost and latency analysis, whereas anonymizing satisfies erasure without
  destroying aggregate history. **Budget enforcement is unaffected either way**
  — the monthly cap sums `budget_ledger` (`agent/gating.py:75`), a table with
  no `person_id` and no foreign key to `persons` or `run_traces`, so a cascade
  could not reach it. The residual is narrower than the missing FK suggests:
  erasure correctness depends on application code rather than on a database
  constraint, so a future code path that forgets has nothing to catch it.
- **`run_traces.tool_call_count` conflates real and skipped tool calls.** Since
  the per-round cap landed, calls skipped for exceeding the cap still receive
  a synthetic `is_error` result (so provider history stays valid) and are
  counted alongside genuinely dispatched ones. Deliberate. No control reads
  this column — it affects operational dashboards only, which would overstate
  real tool usage for any run that hit the cap.
- **The `/account` delete confirmation page is intent friction, not a security
  control.** It can be replayed within the 30-minute session TTL, and anyone
  able to POST the confirmation page can POST `confirm=yes` directly. The real
  access control is underneath it (origin check, valid session, CSRF `jti`
  bound to that session); the page only makes deletion deliberate rather than
  accidental.
- **`updated_at` has no auto-maintain trigger** on `budget_ledger`; the settle
  statement sets it explicitly.
- Migrations use `create table if not exists`, which cannot detect schema drift.

### R13. `delete_person_data` can race an in-flight agent run

A run admitted **before** a user's `/account` delete completes can still be
in flight when the delete finishes, and will write a **fresh** `run_traces`
row for that person **after** the delete — `agent/core.py:294-300` persists
the trace at the *end* of the run, not the beginning, and
`run_traces.person_id` has no foreign key (R12) to catch a write for a
person that was just erased. That fresh row carries the person's
`person_id`, Discord `user_id`, `guild_id`, and the full question text. The
same race applies to `person_gate.admit`'s `mcp_tool_calls` INSERT
(`mcpserver/person_gate.py:51-55`), which can land after
`delete_person_data` has already anonymized that person's earlier rows. The
window is bounded by `answer_timeout_s` (default 60s) — the longest an
already-admitted run can still be executing.

*Mitigation:* the exposure is bounded to at most one straggling row per
delete (the race window opens only once, at the moment of deletion, not
repeatedly), and that row ages out with the standard 90-day `run_traces`
sweep like any other trace. *Why accepted:* closing this fully would
require either a deletion tombstone consulted by every future trace/
tool-call write for that person, or a write-time existence check on every
`run_traces`/`mcp_tool_calls` insert — both add synchronization cost to the
hot request path to shrink a race that already self-heals within 90 days.

---

## Compliance disclaimer

**This project claims no compliance with GDPR, CCPA, SOC 2, HIPAA, or any other
regulatory or certification regime.** The controls described here are
engineering measures taken on a hobby project; they have not been audited,
there is no data-processing agreement, no breach-notification process, no
formal data-subject-request procedure, and no backup-retention guarantee. The
`/account` deletion flow is a best-effort product feature, not a legal
compliance mechanism — and, as R2/R3/R9/R10/R13 document, it does not reach
every copy of every datum.

Do not deploy this for anyone whose data carries a regulatory obligation.

---

## See also

- [`docs/security-findings-2026-07-27.md`](security-findings-2026-07-27.md) — findings table + verification results
- [`docs/data-retention.md`](data-retention.md) — what is collected, for how long, and what deletion does
- [`docs/deployment.md`](deployment.md) — runtime role, Data API, reverse proxy, process model
- [`docs/credible-challenge-security-compliance.md`](credible-challenge-security-compliance.md) — the original challenge brief
