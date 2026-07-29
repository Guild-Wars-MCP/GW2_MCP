"""Read-only privilege assertions against the hardening migration
(supabase/migrations/20260727010000_harden_privileges.sql). These prove: the
Supabase Data API roles (anon/authenticated) are locked out of every app
table AND out of schema public itself, RLS is on everywhere with a runtime
policy, and the app's own runtime role (gw2mcp_app) is least-privilege
(DML only, no superuser, no RLS bypass, no schema CREATE).

Nothing here is asserted about service_role: it is deliberately left with
its Supabase-managed privileges, a documented scope decision (see the
migration file's own comments), not an oversight.

Skipped (not errored) whenever the fixture can't run cleanly: local
Supabase unreachable, OR reachable but migration 20260727010000 hasn't
been applied yet. The latter is detected by probing the migration ledger
directly (`supabase_migrations.schema_migrations`, keyed by version), which
survives a `supabase db reset` that only recreates the database — unlike
inferring "applied" from the `gw2mcp_app` role's existence, since roles are
cluster-scoped and can outlive that kind of reset. On plain Postgres (no
Supabase stack, so no `supabase_migrations` schema at all) this falls back
to the role check. Today, before the migration is applied, every test here
SKIPs; once the user applies it, the exact same tests PASS with no code
change.
"""

from __future__ import annotations

import pytest

from gw2mcp.common.db import create_pool

DSN = "postgresql://postgres:postgres@127.0.0.1:54322/postgres"

TABLES = [
    "cache_entries",
    "name_index",
    "name_index_meta",
    "poi_index",
    "run_traces",
    "persons",
    "identities",
    "mcp_tool_calls",
    "budget_ledger",
]


async def _migration_applied(pool) -> bool:
    """True once 20260727010000_harden_privileges has been applied.

    Probes the Supabase migration ledger directly (keyed by version, so it
    survives a `db reset` that only recreates the database — role objects
    are cluster-scoped and can outlive that). Falls back to checking for
    the `gw2mcp_app` role only when `supabase_migrations` itself doesn't
    exist, i.e. a plain Postgres instance with no Supabase CLI stack.
    """
    try:
        return bool(
            await pool.fetchval(
                "select exists (select 1 from supabase_migrations.schema_migrations"
                " where version = '20260727010000')"
            )
        )
    except Exception:
        return bool(
            await pool.fetchval(
                "select exists (select from pg_roles where rolname = 'gw2mcp_app')"
            )
        )


async def _pool_or_skip():
    try:
        pool = await create_pool(DSN, max_size=5)
    except Exception:
        pytest.skip("local Supabase not running")
    try:
        applied = await _migration_applied(pool)
    except Exception:
        await pool.close()
        pytest.skip("local Supabase not running")
    if not applied:
        await pool.close()
        pytest.skip("migration 20260727010000_harden_privileges not applied")
    return pool


@pytest.mark.integration
async def test_data_api_roles_have_no_table_access():
    pool = await _pool_or_skip()
    try:
        for role in ("anon", "authenticated"):
            exists = await pool.fetchval(
                "select exists (select from pg_roles where rolname = $1)", role
            )
            if not exists:
                continue
            for table in TABLES:
                for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    ok = await pool.fetchval(
                        "select has_table_privilege($1, $2, $3)", role, table, priv
                    )
                    assert not ok, f"{role} has {priv} on {table}"
    finally:
        await pool.close()


@pytest.mark.integration
async def test_data_api_roles_have_no_schema_usage():
    """A per-role `revoke usage on schema public from anon` is a no-op on
    its own: schema public's ACL retains the default PUBLIC grant, which
    confers USAGE on every role regardless of what was revoked from a
    specific role. Table-privilege checks alone (the test above) pass even
    while this gap is open, because has_table_privilege consults the
    table's own ACL, not the schema's — so this needs its own assertion.
    This is exactly the gap the Task 13 fix (`revoke usage on schema public
    from public`) closed."""
    pool = await _pool_or_skip()
    try:
        for role in ("anon", "authenticated"):
            exists = await pool.fetchval(
                "select exists (select from pg_roles where rolname = $1)", role
            )
            if not exists:
                continue
            usage = await pool.fetchval(
                "select has_schema_privilege($1, 'public', 'USAGE')", role
            )
            assert not usage, f"{role} still has USAGE on schema public"
    finally:
        await pool.close()


@pytest.mark.integration
async def test_rls_enabled_everywhere_and_app_role_policied():
    """Beyond just checking a policy named gw2mcp_app_all exists: also pins
    which role(s) it applies to. pg_policies.roles resolves polroles to
    role names for us, using 'public' as the sentinel when a policy was
    created `to public` (Postgres's own view already special-cases the
    all-roles/PUBLIC representation) — so a regression that changed
    `to gw2mcp_app` to `to public` would leave the existence check green
    but flip roles to ['public'], which this test catches."""
    pool = await _pool_or_skip()
    try:
        for table in TABLES:
            rls = await pool.fetchval(
                "select relrowsecurity from pg_class"
                " join pg_namespace n on n.oid = relnamespace"
                " where relname = $1 and n.nspname = 'public'",
                table,
            )
            assert rls, f"RLS off on {table}"
            roles = await pool.fetchval(
                "select roles from pg_policies where schemaname = 'public'"
                " and tablename = $1 and policyname = 'gw2mcp_app_all'",
                table,
            )
            assert roles is not None, f"no runtime policy on {table}"
            assert set(roles) == {"gw2mcp_app"}, (
                f"policy gw2mcp_app_all on {table} applies to {roles},"
                " expected only ['gw2mcp_app']"
            )
    finally:
        await pool.close()


@pytest.mark.integration
async def test_no_rls_drift_across_all_public_tables():
    """Unlike the hardcoded TABLES list above, this walks every ordinary
    table (relkind='r') actually present in schema public right now — so a
    future migration that adds a table without enabling RLS fails this
    test instead of silently shipping an unprotected table."""
    pool = await _pool_or_skip()
    try:
        rows = await pool.fetch(
            "select c.relname, c.relrowsecurity from pg_class c"
            " join pg_namespace n on n.oid = c.relnamespace"
            " where n.nspname = 'public' and c.relkind = 'r'"
        )
        assert rows, "expected at least one ordinary table in schema public"
        offenders = sorted(r["relname"] for r in rows if not r["relrowsecurity"])
        assert not offenders, f"tables without RLS enabled: {offenders}"
    finally:
        await pool.close()


@pytest.mark.integration
async def test_runtime_role_can_do_dml_and_nothing_more():
    """Checks all four DML verbs (not just SELECT) on every table, so the
    test actually matches its own name — the migration grants
    `select, insert, update, delete` to gw2mcp_app, and a regression that
    dropped one of those verbs from the grant would not be caught by a
    SELECT-only check."""
    pool = await _pool_or_skip()
    try:
        for table in TABLES:
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                ok = await pool.fetchval(
                    "select has_table_privilege('gw2mcp_app', $1, $2)", table, priv
                )
                assert ok, f"gw2mcp_app missing {priv} on {table}"
        assert not await pool.fetchval(
            "select rolsuper from pg_roles where rolname='gw2mcp_app'"
        ), "gw2mcp_app is superuser"
        assert not await pool.fetchval(
            "select rolbypassrls from pg_roles where rolname='gw2mcp_app'"
        ), "gw2mcp_app bypasses RLS"
        assert not await pool.fetchval(
            "select has_schema_privilege('gw2mcp_app', 'public', 'CREATE')"
        ), "gw2mcp_app can CREATE in schema public"
    finally:
        await pool.close()
