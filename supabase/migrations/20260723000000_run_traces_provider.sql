-- Multi-provider LLM support: cost lookups now key off (provider, model_id),
-- so traces record which provider ran. Every pre-existing row was an
-- Anthropic run, hence the backfilling default.
alter table run_traces add column if not exists provider text not null default 'anthropic';
