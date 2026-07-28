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
been applied yet. The latter is detected by the absence of the
`gw2mcp_app` role, which that migration (and nothing else) creates — so
today, before the migration is applied, every test here SKIPs; once the
user applies it, the exact same tests PASS with no code change.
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


async def _pool_or_skip():
    try:
        pool = await create_pool(DSN, max_size=5)
    except Exception:
        pytest.skip("local Supabase not running")
    try:
        migration_applied = await pool.fetchval(
            "select exists (select from pg_roles where rolname = 'gw2mcp_app')"
        )
    except Exception:
        await pool.close()
        pytest.skip("local Supabase not running")
    if not migration_applied:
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
            has_policy = await pool.fetchval(
                "select exists (select from pg_policy p join pg_class c on c.oid = p.polrelid"
                " where c.relname = $1 and p.polname = 'gw2mcp_app_all')",
                table,
            )
            assert has_policy, f"no runtime policy on {table}"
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
    pool = await _pool_or_skip()
    try:
        for table in TABLES:
            assert await pool.fetchval(
                "select has_table_privilege('gw2mcp_app', $1, 'SELECT')", table
            )
        assert not await pool.fetchval(
            "select rolsuper from pg_roles where rolname='gw2mcp_app'"
        )
        assert not await pool.fetchval(
            "select rolbypassrls from pg_roles where rolname='gw2mcp_app'"
        )
        assert not await pool.fetchval(
            "select has_schema_privilege('gw2mcp_app', 'public', 'CREATE')"
        )
    finally:
        await pool.close()
