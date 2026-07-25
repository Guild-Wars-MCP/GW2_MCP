-- supabase/migrations/20260724000000_persons_identities.sql
-- Unified identity (spec docs/superpowers/specs/2026-07-24-workos-auth-design.md):
-- WorkOS AuthKit authenticates, these tables are the system of record.

create table if not exists persons (
    person_id               uuid primary key default gen_random_uuid(),
    workos_user_id          text not null unique,          -- JWT `sub`
    tier                    text not null default 'linked',
    gw2_api_key_ciphertext  bytea,                         -- Fernet, encrypted app-side
    prefs                   jsonb not null default '{}',
    created_at              timestamptz not null default now()
);

-- One Discord account per person AND one person per Discord account. The
-- (provider, external_id) shape keeps sign-in-with-Discord-via-WorkOS open
-- as a later flow that writes the same row.
create table if not exists identities (
    provider     text not null,
    external_id  text not null,
    person_id    uuid not null references persons (person_id) on delete cascade,
    linked_at    timestamptz not null default now(),
    primary key (provider, external_id),
    unique (provider, person_id)
);

-- Linked users are gated per-person; unlinked/pre-auth rows stay null.
alter table run_traces add column if not exists person_id uuid;
create index if not exists run_traces_person_idx on run_traces (person_id, created_at);

-- Per-person MCP tool-call rate limiting (aggregate-query style, like the
-- Discord gate). Rows older than 7 days are pruned opportunistically.
create table if not exists mcp_tool_calls (
    person_id   uuid not null,
    tool        text not null,
    created_at  timestamptz not null default now()
);
create index if not exists mcp_tool_calls_person_idx on mcp_tool_calls (person_id, created_at);
