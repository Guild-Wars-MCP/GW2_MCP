# Production Deployment

This document describes how to run gw2mcp against a production (or
production-like, hosted) Supabase/Postgres instance: which credentials to use
where, what the runtime database role can and cannot do, the Supabase Data
API posture, a known residual risk, a portability caveat for hosted Supabase
projects, reverse-proxy guidance, and the process model for horizontal
scaling. It is a factual description of the current implementation, not a
compliance certification — see
[`docs/credible-challenge-security-compliance.md`](credible-challenge-security-compliance.md)
for the broader threat-model exercise this work is part of, and
[`docs/data-retention.md`](data-retention.md) for what is stored and for how
long.

## 1. Credential separation: migrations vs. runtime

Two different Postgres roles are involved, and they must not be the same
connection in production:

- **Migrations** are applied with the privileged connection — `supabase
  migration up` or `supabase db push`, run by an operator as `postgres` (or
  whatever superuser/owner role your Supabase project uses). This is a
  one-time (per-migration) operator action, never something the running
  application does.
- **Runtime** (the MCP server, the Discord bot, the REPL) connects as the
  least-privilege `gw2mcp_app` role via `DATABASE_URL`:

  ```
  DATABASE_URL=postgresql://gw2mcp_app:<password>@host:5432/postgres
  ```

`gw2mcp_app` is created by migration
`supabase/migrations/20260727010000_harden_privileges.sql`
(`create role gw2mcp_app login`) **without a password**. The application
cannot connect with this role until an operator sets one, by hand, after the
migration is applied:

```sql
alter role gw2mcp_app password '<a strong, random password>';
```

Until that `alter role` runs, `DATABASE_URL` pointed at `gw2mcp_app` will
fail to authenticate — there is no default password and none is set by the
migration.

**Enforced by a startup guard** in `create_pool`/`LazyPool`
(`src/gw2mcp/common/db.py`): setting `APP_ENV=production` makes both refuse to
hand back a usable pool if the connected role is superuser, bypasses RLS, or
can create roles (`rolsuper or rolbypassrls or rolcreaterole`, checked against
`pg_roles` for `current_user`) — i.e. it refuses a privileged connection (such
as `postgres`) at runtime in production. `create_pool` only runs that check
when `forbid_privileged=True`; the three call sites
(`mcpserver/deps.py`, `agent/core.py`, `agent/adapters/discord_bot.py`) all
pass `forbid_privileged=(settings.app_env == "production")`, so the check is a
no-op in the `dev` default and active whenever `APP_ENV=production` is set.
On detection, `create_pool` closes the pool it just opened and raises
`RuntimeError` naming `gw2mcp_app` and this document. `LazyPool` retries
rather than latching a permanent failure (the same fail-closed retry
behavior it already has for a database that's merely down — gates deny while
the pool is absent), but logs this specific case at `ERROR` rather than the
generic "database unreachable" `WARNING`, so a `postgres`-role misconfiguration
in production shows up loudly in logs instead of retrying silently forever.

## 2. What the runtime role (`gw2mcp_app`) actually has

Per the hardening migration, `gw2mcp_app` gets:

- `USAGE` on schema `public`.
- `SELECT, INSERT, UPDATE, DELETE` on all 9 application tables
  (`cache_entries`, `name_index`, `name_index_meta`, `poi_index`,
  `run_traces`, `persons`, `identities`, `mcp_tool_calls`, `budget_ledger`),
  granted both directly and via `alter default privileges` so future tables
  created in `public` inherit the same DML-only grant.
- Row-level security is enabled on every one of those tables, with a single
  permissive policy (`gw2mcp_app_all`, `for all ... using (true) with check
  (true)`) scoped `to gw2mcp_app` only — no other role is named in any
  policy.

`gw2mcp_app` explicitly does **not** have: any DDL privilege (no `CREATE` on
schema `public`), table ownership, `BYPASSRLS`, or `rolsuper`/`rolcreaterole`.
There are also no sequence grants, because the schema has no sequences —
every primary key in the app's tables is a `uuid` or similar non-serial type,
confirmed by grepping the migrations for `serial`/`GENERATED .. AS IDENTITY`
(no hits).

All of the above is exercised by
[`tests/test_db_privileges_integration.py`](../tests/test_db_privileges_integration.py)
against a live Postgres — the tests assert the DML grants, the RLS
enable-and-policy state (including a check that no *other* table in `public`
was left without RLS), and that `gw2mcp_app` fails the superuser/BYPASSRLS/
CREATE checks. Those tests currently **skip** (not fail) until both
`20260727000000_budget_ledger` and `20260727010000_harden_privileges` are
applied — see §8.

## 3. Supabase Data API (PostgREST)

Today, `supabase/config.toml` has:

```toml
[api]
enabled = true
```

This application **never uses PostgREST** — every table access goes through
a direct `asyncpg` connection over `DATABASE_URL` (see
[`docs/data-retention.md`](data-retention.md#access-boundary)). There is no
code path anywhere in this repo that calls the Supabase REST/Data API.

Because of that, the recommended production posture is to **disable the
Data API entirely**:

- Locally / self-hosted: set `enabled = false` under `[api]` in
  `supabase/config.toml`.
- Hosted Supabase project: disable the Data API for the project in the
  Supabase dashboard (project settings), which achieves the same thing
  without touching `config.toml`.

If the Data API is left on anyway (e.g. because other, unrelated parts of a
shared Supabase project still use it), the hardening migration already
revokes `anon`/`authenticated` (the Data API's own roles) as defense in
depth:

- Per-role revokes of all table privileges on every table in `public`.
- A revoke of schema `public`'s own `USAGE`-via-`PUBLIC` grant
  (`revoke usage on schema public from public`), which closes a gap a
  per-role revoke alone cannot: Postgres installs a `PUBLIC` grant of schema
  `USAGE` by default, and a role can hold `USAGE` purely by virtue of that
  `PUBLIC` grant even after its own explicit grants are revoked. Revoking
  from `PUBLIC` directly is the only way to remove that.
- RLS with no policy for `anon`/`authenticated` on any table (§2), so even a
  legacy grant that somehow survived would still be denied by RLS.

Both `tests/test_db_privileges_integration.py::test_data_api_roles_have_no_table_access`
and `::test_data_api_roles_have_no_schema_usage` assert this directly against
a live database (skipping both `anon` and `authenticated` if either role
doesn't exist, e.g. on plain Postgres with no Supabase stack).

## 4. Residual risk: `service_role`

The hardening migration **deliberately does not touch `service_role`** —
Supabase's own tooling (Studio, CLI, some managed features) depends on it
retaining its privileges, and revoking from it was ruled out of scope for
this migration.

Verified directly against a local Supabase Postgres instance (`pg_roles`,
`pg_class.relacl`): `service_role` keeps `rolbypassrls = true` (RLS bypass),
plus schema `USAGE` and, on every application table, the `TRUNCATE`,
`REFERENCES`, `TRIGGER`, and `MAINTAIN` privileges (Postgres ACL letters
`Dxtm`) via Supabase's own pre-existing grants — independent of anything
`gw2mcp_app_all`'s policy does, since `BYPASSRLS` roles never consult RLS
policies at all.

Concretely: **anyone holding the Supabase `service_role` key can `TRUNCATE`
every application table over a direct Postgres connection** (or via any tool
that authenticates as `service_role`), because `TRUNCATE` does not require
`SELECT`/`DELETE` and is not subject to RLS. This is a real, live capability
today, not a hypothetical.

Mitigation, in order of effectiveness:

1. **Disable the Data API** (§3) — most exposure paths for the service key
   assume PostgREST is reachable; if it isn't in use, there is less reason
   to distribute the service key at all, and fewer places it can leak from.
2. **Treat the service key as a production secret** with the same handling
   rigor as a database superuser password: restrict who has it, never put it
   in a place a runtime process reads from (this app's own runtime never
   needs it — it authenticates as `gw2mcp_app`), and rotate it if you
   suspect exposure.

This is a documented, accepted scope boundary — not an oversight. See
`supabase/migrations/20260727010000_harden_privileges.sql`'s own comments
for the same reasoning at the point the trade-off was made.

## 5. Portability warning: schema ownership

The migration's schema-level statements —

```sql
grant usage on schema public to gw2mcp_app;
...
revoke usage on schema public from public;
```

— only succeed because, **on the local/self-hosted stack this plan was
built against, `postgres` owns the database** (`pg_database.datdba` for
database `postgres` resolves to `postgres`), and schema `public` is owned by
the special role `pg_database_owner`, which automatically includes whoever
owns the current database. That makes `postgres` an implicit owner of
schema `public` locally, with `GRANT`/`REVOKE` rights on it.

**On a hosted Supabase project, the database is typically owned by
`supabase_admin`, not `postgres`.** In that case `postgres` is *not* a member
of `pg_database_owner` for that database, does not own schema `public`, and
`grant usage on schema public to gw2mcp_app` (run as `postgres`) will error
with an insufficient-privilege failure — rolling back the whole migration
transaction.

**Before applying this migration to any hosted or unfamiliar project,
check who owns the database first:**

```sql
-- via psql
\l
-- or directly
select datname, pg_catalog.pg_get_userbyid(datdba) as owner
from pg_database where datname = current_database();
```

If the owner is not the role you intend to run the migration as, either run
the migration as the actual owner (or a role granted the owner's privileges),
or adjust the schema-level statements accordingly before applying. Do not
apply blind against a project you haven't checked.

(For completeness, also verified locally: `postgres`'s own `rolsuper` is
`false` — see §9/comment fix below — so on Supabase, "run the migration as
postgres" already means "run it as a non-superuser role with its own,
explicit ACL entries," not an unconditional bypass of ownership rules.)

## 6. Reverse proxy

The MCP HTTP server currently binds `127.0.0.1` unconditionally
(`server.run(transport="http", host="127.0.0.1", port=port)` in
`src/gw2mcp/mcpserver/__main__.py` — this is hardcoded, not merely a
default with no override today). A reverse proxy is therefore **required**
for any external access; the server will never itself listen on a
non-loopback interface.

Recommended proxy responsibilities:

- **TLS termination.** The MCP server speaks plain HTTP; put TLS at the
  proxy.
- **Request body size cap.** Mirror the app-level cap at the proxy layer as
  defense in depth. For nginx:

  ```nginx
  client_max_body_size 256k;
  ```

  This mirrors the app-level cap shipped in Task 18 of the
  security-hardening plan: `Settings.http_max_body_bytes` (default
  `262_144` bytes = 256 KiB), enforced by `BodyLimitMiddleware`
  (`src/gw2mcp/mcpserver/bodylimit.py`). It's wired in via FastMCP's own
  supported `middleware=` hook — `src/gw2mcp/mcpserver/__main__.py` passes
  `middleware=[Middleware(BodyLimitMiddleware, max_bytes=...)]` into
  `server.run(transport="http", ...)`, rather than hand-wrapping the ASGI
  app returned by `http_app()`. It rejects a request whose declared
  `Content-Length` exceeds the cap before reading any body, and aborts a
  chunked/streamed body the instant the running total crosses the cap
  mid-request. The nginx value above is chosen to match the app-level
  default so the two layers agree.
- Standard forwarding headers (`X-Forwarded-For`, `X-Forwarded-Proto`) if you
  want the app to see real client IPs/scheme — the app does not currently
  read either, so this is optional today.

## 7. Process model

- **Admission (rate limiting + budget kill-switch) is correct across
  processes.** The atomic budget-ledger admission check
  (`src/gw2mcp/agent/gating.py`) and the per-person MCP tool-call gate
  (`src/gw2mcp/mcpserver/person_gate.py`) both serialize on a Postgres
  session-scoped advisory lock (`pg_advisory_xact_lock`), which is a
  cluster-wide primitive, not a process-local `asyncio.Lock`. Because the
  lock lives in Postgres rather than in any one process's memory,
  **horizontally scaling the HTTP MCP server (multiple `gw2mcp-server
  --transport http` processes behind the reverse proxy) is safe** — all
  instances contend on the same lock keys and cannot double-admit past the
  budget or a rate limit.
- **The Discord bot remains one process per bot token.** `gw2mcp-discord`
  logs in to the Discord gateway with `DISCORD_TOKEN`; Discord does not
  support multiple concurrent gateway sessions for the same bot token doing
  the same work, so this process is not a horizontal-scaling target the way
  the HTTP server is. Run exactly one `gw2mcp-discord` process per bot
  token/environment.
- **The retention sweeper runs in more than one place by design, not by
  accident:** the Discord bot's `setup_hook` starts it
  (`src/gw2mcp/agent/adapters/discord_bot.py`), and each standalone HTTP MCP
  server also starts its own copy by default
  (`ServerDeps.build(start_sweeper=True)` in `src/gw2mcp/mcpserver/deps.py`).
  It is suppressed only for the Discord bot's *embedded* in-process MCP
  server (`start_sweeper=False` in `src/gw2mcp/agent/mcp_client.py`), to
  avoid double-sweeping the same tables from two loops in the same process.
  If you run N standalone HTTP servers, you get N independent sweep loops
  all issuing the same idempotent age-based deletes — harmless but worth
  knowing about when reading Postgres logs. See
  [`docs/data-retention.md`](data-retention.md#enforcement-mechanism) for the
  full per-process breakdown.

## 8. Migration apply order

`supabase/migrations/20260727010000_harden_privileges.sql` has a **hard
dependency** on `supabase/migrations/20260727000000_budget_ledger.sql`
being applied first: the hardening migration's RLS/policy loop and its
`grant`/`alter default privileges` statements operate over a table list that
includes `budget_ledger`, which does not exist until the budget-ledger
migration creates it. Applying `20260727010000` without `20260727000000`
first will fail.

`supabase migration up` (and `supabase db push`) apply pending migrations in
filename order, so this is automatic as long as you run the standard CLI
command rather than applying a single migration file by hand.

**As of this writing, the local dev stack has neither migration applied** —
`supabase_migrations.schema_migrations` stops at `20260724000000`. This means
the concurrency tests that depend on `budget_ledger` and the privilege tests
in §2/§3 are currently skipping locally, not passing; both will start
running (and are expected to pass) once you run `supabase migration up`
locally.

## 9. Migration comment correction

While writing this document, a comment in
`supabase/migrations/20260727010000_harden_privileges.sql` was checked
against a live database and found to overclaim: it described `postgres` as
"superuser, bypasses ACLs." Querying `pg_roles` directly
(`select rolsuper from pg_roles where rolname = 'postgres'`) returns `false`
— on Supabase, `supabase_admin` is the actual superuser, and `postgres` is an
ordinary (if highly privileged) role. `postgres` keeps schema `USAGE` the
same way `gw2mcp_app` and `service_role` do: via its own explicit ACL entry,
not superuser bypass. The comment wording was corrected in place (no SQL
statement changed); see that file for the current text.
