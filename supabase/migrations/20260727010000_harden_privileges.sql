-- Credible-challenge C4/C5: encode isolation in the schema instead of relying
-- on platform defaults. Safe on fresh rebuilds and existing installations.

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

-- 4. Length constraints as defense in depth (app enforces first; truncate
--    any legacy rows so the constraints validate).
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
