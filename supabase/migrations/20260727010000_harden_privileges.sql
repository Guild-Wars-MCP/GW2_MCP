-- Credible-challenge C4/C5: encode isolation in the schema instead of relying
-- on platform defaults. Safe on fresh rebuilds and existing installations.
-- Hard dependency: 20260727000000_budget_ledger.sql must already be applied
-- (budget_ledger is one of the tables the RLS/policy loop and Data API
-- revokes below act on, and must exist first).

-- 1. Least-privilege runtime role (password set by the operator:
--    alter role gw2mcp_app password '...'; see docs/deployment.md).
do $$ begin
  if not exists (select from pg_roles where rolname = 'gw2mcp_app') then
    create role gw2mcp_app login;
  end if;
end $$;
grant usage on schema public to gw2mcp_app;
grant select, insert, update, delete on all tables in schema public to gw2mcp_app;
alter default privileges in schema public
  grant select, insert, update, delete on tables to gw2mcp_app;

-- 2. RLS everywhere, with a permissive policy ONLY for the runtime role.
--    Data API roles (anon/authenticated) get no policy -> denied even if a
--    legacy project's default grants exposed these tables.
do $$
declare t text;
begin
  foreach t in array array['cache_entries','name_index','name_index_meta',
                           'poi_index','run_traces','persons','identities',
                           'mcp_tool_calls','budget_ledger'] loop
    execute format('alter table %I enable row level security', t);
    execute format(
      'drop policy if exists gw2mcp_app_all on %I', t);
    execute format(
      'create policy gw2mcp_app_all on %I for all to gw2mcp_app'
      ' using (true) with check (true)', t);
  end loop;
end $$;

-- 3. Revoke Data API roles outright (guarded: absent on plain Postgres).
do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    if exists (select from pg_roles where rolname = r) then
      execute format('revoke all on all tables in schema public from %I', r);
      execute format('revoke usage on schema public from %I', r);
      execute format(
        'alter default privileges in schema public revoke all on tables from %I', r);
    end if;
  end loop;
end $$;
revoke create on schema public from public;
-- The per-role revokes above are not enough: schema public's ACL still
-- carries the PUBLIC grant (=U/pg_database_owner) that Postgres installs by
-- default, which confers USAGE on every role regardless of what was revoked
-- from anon/authenticated individually. A per-role REVOKE cannot remove a
-- privilege a role holds only by virtue of being (implicitly) PUBLIC — the
-- PUBLIC pseudo-role's own grant has to be revoked directly, or
-- has_schema_privilege('anon', 'public', 'USAGE') stays true. gw2mcp_app,
-- postgres, and service_role are unaffected: they keep USAGE via their own
-- explicit grants (gw2mcp_app's grant above; postgres has its own
-- pre-existing explicit grant on schema public — on Supabase, postgres is
-- NOT the superuser (rolsuper=false), supabase_admin is, so this is an
-- ordinary role-level grant like the others, not a superuser bypass;
-- service_role has its own Supabase-managed grant), none of which route
-- through PUBLIC.
-- Side effect: this also strips the PUBLIC-derived USAGE that authenticator,
-- supabase_auth_admin, and supabase_storage_admin were otherwise only
-- getting the same way. Verified harmless on this stack: GoTrue and Storage
-- operate against their own auth/storage schemas with a pinned search_path
-- and never touch public.* — if that ever changes, they will need their own
-- explicit grant added here.
revoke usage on schema public from public;

-- 4. Length constraints as defense in depth (app enforces first). Legacy
--    rows in run_traces/mcp_tool_calls are truncated below so the new
--    constraints validate against them. identities.external_id and
--    persons.workos_user_id are deliberately NOT truncated: silently
--    rewriting an identity key would corrupt the login/link mapping between
--    a person and their external account, so if a legacy value ever exceeds
--    the bound the ALTER TABLE below must fail loudly and get fixed by
--    hand, not get silently mangled.
update run_traces set question = left(question, 2000) where char_length(question) > 2000;
update run_traces set error = left(error, 500) where char_length(error) > 500;
update mcp_tool_calls set tool = left(tool, 128) where char_length(tool) > 128;
alter table run_traces add constraint run_traces_question_len
  check (char_length(question) <= 2000);
alter table run_traces add constraint run_traces_error_len
  check (error is null or char_length(error) <= 500);
alter table mcp_tool_calls add constraint mcp_tool_calls_tool_len
  check (char_length(tool) <= 128);
alter table identities add constraint identities_external_id_len
  check (char_length(external_id) <= 64);
alter table persons add constraint persons_workos_id_len
  check (char_length(workos_user_id) <= 255);
