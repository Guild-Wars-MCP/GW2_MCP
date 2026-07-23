-- Phase 2: index for the guild-scoped rate-limit query in the Discord
-- adapter's admission gate (agent/gating.py). Mirrors run_traces_user_idx;
-- index only, no new table, per the Phase 1 migration's design intent.
create index if not exists run_traces_guild_idx on run_traces (guild_id, created_at);
