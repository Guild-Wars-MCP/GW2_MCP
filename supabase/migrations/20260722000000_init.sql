-- gw2mcp Phase 1 schema: TTL cache, name->id index, run traces.
-- Applied to the local Supabase Postgres (port 54322) via `supabase migration up`.

-- Generic TTL key/value cache (spec §6.4). Namespaces in use:
--   wiki_page (24h), wiki_search (1h), gw2_static (build-scoped keys, long TTL),
--   gw2_prices (5min), gw2_meta (build-id bookkeeping), answers (P1, not built yet).
create table if not exists cache_entries (
    namespace   text not null,
    key         text not null,
    value       jsonb not null,
    expires_at  timestamptz not null,
    created_at  timestamptz not null default now(),
    primary key (namespace, key)
);
create index if not exists cache_entries_expires_idx on cache_entries (expires_at);

-- Durable name->id lookup for GW2 API entities (items, skills). Not a cache:
-- populated lazily by a background warm task, invalidated by game-build change
-- recorded in name_index_meta.
create table if not exists name_index (
    kind        text not null,          -- 'item' | 'skill'
    entity_id   bigint not null,
    name        text not null,
    name_lower  text not null,
    primary key (kind, entity_id)
);
create index if not exists name_index_lookup_idx on name_index (kind, name_lower);

create table if not exists name_index_meta (
    kind           text primary key,
    populated      boolean not null default false,
    indexed_count  integer not null default 0,
    total_count    integer,
    build_id       integer,
    updated_at     timestamptz not null default now()
);

-- One row per agent run: the queryable subset of RunTrace (full detail goes to
-- logs/runs.jsonl). user_id/guild_id are null until the Phase 2 Discord adapter;
-- Phase 2 rate limits and the budget kill-switch are aggregate queries over this
-- table, so no separate counters table is needed.
create table if not exists run_traces (
    run_id           uuid primary key,
    created_at       timestamptz not null default now(),
    question         text not null,
    model_id         text not null,
    rounds_used      integer not null,
    tool_call_count  integer not null,
    input_tokens     integer not null,
    output_tokens    integer not null,
    cost_usd         numeric(10, 6),
    latency_ms       integer not null,
    timed_out        boolean not null default false,
    hit_round_cap    boolean not null default false,
    error            text,
    user_id          text,
    guild_id         text
);
create index if not exists run_traces_created_idx on run_traces (created_at);
create index if not exists run_traces_user_idx on run_traces (user_id, created_at);
