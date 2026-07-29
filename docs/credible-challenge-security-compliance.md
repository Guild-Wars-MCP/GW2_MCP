# Credible Challenge: Security and Compliance Hardening

Use this document as the task brief for Claude Code. Treat every claim below
as a hypothesis to verify against the repository and current behavior. Do not
silently accept the proposed remediation when a smaller or safer design better
fits the system.

## Objective

Review and harden `gw2mcp` against realistic abuse, privacy failures, and
deployment mistakes. Implement verified fixes for confirmed findings without
weakening existing authentication, availability, grounding, or test behavior.

The desired outcome is not merely passing tests. The controls must continue to
hold under concurrency, partial failure, legacy Supabase project defaults, and
users attempting to revoke access.

## Working Rules

1. Read the relevant specifications, migrations, implementation, and tests
   before changing code.
2. Verify each finding. If it is incorrect, document the evidence and do not
   implement a speculative fix.
3. Preserve unrelated work and avoid destructive Git operations.
4. Add regression tests that fail against the current vulnerable behavior and
   pass after the fix.
5. Use parameterized SQL. Do not introduce `SECURITY DEFINER` functions unless
   their necessity, `search_path`, authorization checks, grants, and revocations
   are explicitly justified.
6. Keep server-only data unavailable to Supabase `anon` and `authenticated`
   roles even if platform defaults change.
7. Never place GW2 API keys, OAuth codes, bearer tokens, signing keys, or
   plaintext credentials in logs, traces, exceptions, fixtures, or snapshots.
8. Run the full verification suite at the end and report any unverified
   deployment assumptions.

## System Context

- Python 3.12 application using FastMCP, Discord, WorkOS AuthKit, and direct
  `asyncpg` access to Supabase Postgres.
- Public MCP tools retrieve Guild Wars 2 wiki and API data.
- Account-aware tools decrypt a stored per-person GW2 API key.
- Discord and authenticated MCP calls are subject to rate and spending limits.
- Supabase Data API exposes `public` and `graphql_public` schemas in local
  configuration.
- Migrations are imperative and live in `supabase/migrations/`.

## Challenge 1: Prove the Spending Guard Is Atomic

### Evidence

- `src/gw2mcp/agent/gating.py` reads monthly spend and request counts, returns
  `ALLOW`, and records cost only after the agent run completes.
- Discord serializes calls per Discord user, but not coordinated calls from
  different users.
- `src/gw2mcp/mcpserver/person_gate.py` counts and inserts tool-call records in
  separate statements.

### Adversarial scenario

At least 20 different users send requests at the same instant when monthly
spend is just below the configured cap. Every gate observes the old spend and
admits work. The eventual aggregate exceeds the intended hard limit.

For MCP calls, one authenticated person sends many concurrent tool requests.
Separate count-then-insert operations admit more calls than the configured
window permits.

### Required result

- Admission consumes or reserves quota atomically.
- Concurrent requests cannot all claim the same remaining capacity.
- A failed or cancelled LLM run does not leave permanent phantom cost without
  an explicit and documented reconciliation policy.
- The design remains correct across multiple processes.
- Database failures fail closed.

Consider a transactional counter or reservation ledger with row locking or an
atomic SQL operation. Do not rely solely on process-local locks.

### Required tests

- A concurrency test where many distinct users race the monthly budget.
- A concurrency test where one person races the MCP tool limit.
- A failure/cancellation test for reservations.
- A multi-instance-compatible test structure that does not assume a shared
  Python lock.

## Challenge 2: Make Revocation Match the User Promise

### Evidence

`unlink_discord()` deletes only the Discord identity row. It does not clear the
stored GW2 key, delete the person, revoke WorkOS sessions, or invalidate all
account caches. The README currently describes `/unlink` as revoking
authorization.

### Adversarial scenario

A user invokes `/unlink`, believing access to their account data has been
revoked. Their encrypted GW2 API key remains attached to the WorkOS person and
continues to work from an authenticated MCP client.

### Required result

Choose and document an unambiguous product model:

- `/unlink` only disconnects Discord, with accurate user-facing language; or
- a separate destructive “revoke/delete account data” operation clears the GW2
  credential, identity mappings, sessions where supported, cached private
  data, and retained personal telemetry.

Do not silently turn `/unlink` into account deletion if that would surprise
users. Make the least-destructive behavior explicit and provide a separate
confirmed deletion path if necessary.

### Required tests

- Verify the precise state remaining after Discord unlink.
- Verify credential clearing and cache invalidation for the full revocation
  path.
- Verify idempotency.
- Verify one person cannot revoke another person’s data.

## Challenge 3: Establish a Data-Retention and Deletion Boundary

### Evidence

- `src/gw2mcp/agent/tracelog.py` writes a full dataclass representation to
  `logs/runs.jsonl`.
- `run_traces` stores the complete question plus stable user, guild, and person
  identifiers.
- No repository policy defines retention duration, access controls,
  pseudonymization, deletion propagation, or backup expectations.
- JSONL permissions depend on the process umask.

### Adversarial scenario

A user puts personal information into a question and later requests deletion.
The data remains in Postgres and an append-only JSONL file with no supported
way to locate and remove all copies.

### Required result

- Document what data is collected, its purpose, retention period, access
  boundary, and deletion behavior.
- Minimize trace contents to what is needed for rate limiting, cost accounting,
  and debugging.
- Decide whether raw questions and full tool arguments are necessary.
- Enforce retention in a reliable scheduled or operational mechanism rather
  than only during unrelated user requests.
- Create sensitive local files with owner-only permissions.
- Define how account deletion affects relational traces and filesystem logs.
- Do not claim GDPR, CCPA, SOC 2, or HIPAA compliance merely from code changes.

### Required tests

- Trace redaction/minimization tests.
- Retention-boundary tests.
- Deletion propagation tests.
- File-permission test on supported POSIX systems.

## Challenge 4: Encode Database Isolation in Migrations

### Evidence

- `supabase/config.toml` exposes the `public` schema through the Data API.
- Application tables, including `persons`, `identities`, `run_traces`, and
  `mcp_tool_calls`, are created in `public`.
- No current migration enables RLS or explicitly revokes Data API roles.
- The inspected local database currently grants neither `anon` nor
  `authenticated` table access, but this depends on current platform defaults.
- The application connects directly to Postgres and does not need client-side
  Data API access to these tables.

### Adversarial scenario

The migrations are applied to a legacy or differently configured Supabase
project whose default privileges expose new `public` tables. Personal
identities, traces, or encrypted credentials become reachable through
PostgREST without an application-code change.

### Required result

- Prefer moving server-only tables into a non-exposed schema if migration
  compatibility permits.
- Otherwise explicitly revoke all unnecessary privileges from `PUBLIC`,
  `anon`, and `authenticated`, and enable RLS as defense in depth.
- Encode future default privileges so newly created objects fail closed.
- Grant the runtime role only the operations it needs.
- Ensure migrations remain safe for existing installations and fresh rebuilds.
- Document whether the Supabase Data API can be disabled entirely.

### Required verification

Query `pg_class`, `pg_namespace`, `pg_policy`, and privilege functions to prove:

- `anon` cannot read or mutate private tables.
- `authenticated` cannot read or mutate private tables.
- the runtime application role can perform its required operations;
- RLS/grants remain safe on both fresh and upgraded databases.

Run Supabase database security and performance advisors after the change.

## Challenge 5: Remove Runtime Superuser Dependence

### Evidence

`Settings.database_url` defaults to the local `postgres` superuser DSN. This is
appropriate for local development but unsafe as a production runtime pattern.

### Adversarial scenario

An application dependency is compromised or a future SQL injection is
introduced. The process credential can alter schema, roles, policies, and all
database data rather than only the application’s required rows.

### Required result

- Define a dedicated runtime database role.
- Separate migration credentials from runtime credentials.
- Grant the runtime role only required schema usage, table DML, and sequence
  privileges.
- Prevent DDL, role administration, ownership, and RLS bypass.
- Add a production startup check or deployment guidance that makes accidental
  superuser use difficult.
- Preserve the simple local-development workflow.

## Challenge 6: Treat Discord as a Third-Party Secret Boundary

### Evidence

- Discord `/setkey` sends the raw GW2 key through a Discord modal.
- `handle_setkey_submit()` encrypts and stores any non-empty input without
  validating it.
- The browser `/account` flow validates the key with `/v2/tokeninfo` before
  storage.

### Adversarial scenario

A user assumes “ephemeral” means Discord never processes the key. They submit a
secret through Discord, or submit malformed/oversized content that is stored
durably and only discovered later.

### Required result

Prefer directing users to the authenticated `/account` browser flow and
retiring `/setkey`. If `/setkey` remains:

- document that Discord processes the submitted value;
- validate it before storage;
- impose a strict length and format bound;
- never echo it;
- ensure error logging cannot include modal values or HTTP authorization
  headers;
- preserve secure cache invalidation.

Do not describe Discord transport as end-to-end encrypted unless that can be
proved from authoritative Discord documentation.

## Challenge 7: Bound Untrusted Inputs and Resource Consumption

Review all externally influenced strings and collections, including:

- Discord questions;
- MCP tool arguments;
- browser forms and cookies;
- OAuth state and callback parameters;
- wiki search/page titles;
- GW2 character names;
- cache keys;
- provider/tool/tier/external identity fields.

### Required result

- Define defensible maximum lengths and collection sizes.
- Enforce request-body limits at the application and documented proxy layer.
- Reject oversized values before upstream HTTP or database work.
- Add database constraints where they provide defense in depth.
- Keep model-generated batches within bounded upstream request budgets.
- Return generic client errors without reflecting secret or attacker-controlled
  content into logs.

### Required tests

Cover boundary, just-over-boundary, Unicode, malformed input, and excessive
parallelism cases.

## Regression Constraints

The final implementation must preserve:

- purpose-scoped HMAC tokens;
- browser nonce binding for OAuth callbacks;
- session-bound CSRF checks;
- escaped HTML and restrictive browser security headers;
- parameterized SQL;
- GW2 keys in authorization headers rather than URLs;
- in-memory-only caching of private GW2 account responses;
- fail-closed behavior when authentication or persistence is unavailable;
- rejection of spoofed remote `gw2mcp_person_id` metadata;
- existing wiki/API grounding and citation behavior;
- Discord ephemeral responses for private account information.

## Verification Commands

Discover current CLI syntax with `--help` before invoking commands that may
change across versions.

At minimum run:

```sh
uv run pytest -q
uv run ruff check src tests eval
uvx pip-audit --path .venv/lib/python3.12/site-packages
supabase db advisors --local --type security
supabase db advisors --local --type performance
```

Also run database integration tests against a fresh migration and an upgraded
database. Record commands and results in the final report.

## Deliverables

1. Code and migrations for every confirmed finding being fixed.
2. Regression and concurrency tests.
3. A concise threat-model update covering trust boundaries, protected assets,
   likely attackers, and accepted residual risks.
4. Data-retention and account-deletion documentation.
5. Production database role and deployment guidance.
6. A final findings table with:
   - original hypothesis;
   - confirmed, mitigated, rejected, or accepted status;
   - supporting evidence;
   - files changed;
   - verification performed;
   - residual risk.

## Completion Standard

Do not report completion solely because tests pass. Completion requires
evidence that:

- concurrent admission cannot exceed reserved quotas through a check/use race;
- revocation semantics match the UI and documentation;
- private database tables remain inaccessible through Data API roles;
- production runtime does not require a superuser;
- sensitive telemetry has a defined, enforced lifecycle;
- no supported credential-entry path stores an unvalidated secret;
- untrusted inputs have explicit resource bounds;
- all existing and new tests pass.

