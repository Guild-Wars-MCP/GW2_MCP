"""Environment-driven configuration shared by the MCP server and the agent core."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # LLM provider (agent core only; the MCP server never needs these).
    # MODEL_ID is interpreted by whichever provider is active — a bare model id
    # for anthropic/openai, a vendor-prefixed id (anthropic/claude-sonnet-5)
    # for openrouter. The (provider, model) pair must have a pricing entry in
    # agent/costs.py or AgentCore refuses to start (fail-closed budget policy).
    llm_provider: Literal["anthropic", "openai", "openrouter"] = "anthropic"
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    openrouter_api_key: str = ""
    model_id: str = "claude-sonnet-5"
    max_tokens: int = 16_000
    max_tool_rounds: int = 8
    # Hard fan-out cap per round: a model that requests more tool calls than
    # this in one turn only gets the first `max_tool_calls_per_round`
    # executed; every extra request still gets an is_error ToolResult (never
    # a silently dropped one) so the provider's history stays valid.
    max_tool_calls_per_round: int = 8
    answer_timeout_s: float = 60.0
    # "adaptive" | "off". Anthropic-only; other providers ignore it. Opus 4.7+
    # runs WITHOUT thinking when the parameter is omitted (unlike Sonnet 5,
    # where adaptive is the default) — so send it explicitly. Set "off" only
    # for models without adaptive support (Haiku 4.5).
    thinking: str = "adaptive"
    # "" (API default) | low | medium | high | xhigh | max.
    # Anthropic: sent as output_config.effort (4.6+ models). OpenAI: mapped to
    # reasoning_effort; OpenRouter: mapped to reasoning.effort — both clamp
    # xhigh/max down to high (their scales stop there).
    effort: str = ""

    # Deployment environment. "production" flips on the startup guard in
    # common/db.py that refuses a privileged (superuser/BYPASSRLS/CREATEROLE)
    # database role — see docs/deployment.md.
    app_env: Literal["dev", "production"] = "dev"

    # Persistence — local Supabase Postgres, direct connection (not PostgREST)
    database_url: str = "postgresql://postgres:postgres@127.0.0.1:54322/postgres"

    # Wiki client
    wiki_api_url: str = "https://wiki.guildwars2.com/api.php"
    wiki_base_url: str = "https://wiki.guildwars2.com/wiki/"
    wiki_user_agent: str = "GW2AnswersBot/0.1 (contact: dpuggie@gmail.com)"
    wiki_rate_per_sec: float = 2.0
    wiki_page_max_chars: int = 32_000  # ~8k tokens at ~4 chars/token (spec §6.2)
    wiki_page_ttl_s: int = 24 * 3600
    wiki_search_ttl_s: int = 3600
    wiki_timer_ttl_s: int = 6 * 3600

    # GW2 API client
    gw2_api_url: str = "https://api.guildwars2.com/v2"
    gw2_prices_ttl_s: int = 300
    gw2_static_ttl_s: int = 14 * 24 * 3600  # belt-and-suspenders; build id is in the key
    gw2_build_ttl_s: int = 300
    gw2_daily_ttl_s: int = 3600
    gw2_account_ttl_s: int = 60  # private account data, in-memory cache only
    gw2_tokeninfo_ttl_s: int = 300

    # MCP transport: unset -> in-memory server in the same process
    mcp_server_url: str = ""
    mcp_http_port: int = 8720
    # Credible-challenge C7: cap request bodies at the ASGI layer before
    # FastMCP buffers/parses them (see mcpserver/bodylimit.py).
    http_max_body_bytes: int = 262_144

    # Discord adapter (spec §6.5)
    discord_token: str = ""
    discord_dev_guild_id: str = ""  # set -> instant guild-scoped sync; unset -> global (prod)
    discord_db_pool_size: int = 5  # shared pool: admission-gate reads + trace writes

    # /gw2 conversation session memory (in-memory only; lost on restart)
    conversation_ttl_s: float = 1800.0
    conversation_max_turns: int = 5
    conversation_answer_max_chars: int = 4000

    # WorkOS auth + unified identity (spec docs/superpowers/specs/2026-07-24-workos-auth-design.md)
    # AuthKit authenticates; Postgres (persons/identities) is the system of record.
    workos_client_id: str = ""
    workos_api_key: str = ""  # secret key, used only for the link-flow code exchange
    authkit_domain: str = ""  # e.g. https://your-app.authkit.app
    public_base_url: str = ""  # public HTTPS origin of the HTTP MCP server (also hosts /link/*)
    link_signing_key: str = ""  # HMAC key for /link state tokens
    link_state_ttl_s: float = 600.0
    account_session_ttl_s: float = 1800.0  # /account browser session lifetime
    # Fernet key for GW2 API keys at rest. Generate:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    gw2_key_encryption_key: str = ""
    # OAuth-required HTTP MCP. Fail-closed: enabling without authkit_domain +
    # public_base_url raises at startup rather than serving open.
    mcp_auth_enabled: bool = False
    mcp_person_rate_max: int = 60  # MCP tool calls per person per window
    mcp_person_rate_window_s: float = 600.0

    # Rate limiting & budget kill-switch (spec §6.6). The rate limits below
    # count rows in run_traces; the monthly budget does NOT -- since the C1
    # ledger fix it sums budget_ledger instead (see monthly_budget_usd).
    rate_limit_user_max: int = 5
    rate_limit_user_window_s: float = 600.0  # 10 min
    rate_limit_guild_max: int = 30
    rate_limit_guild_window_s: float = 3600.0  # 1 hour
    # Per-tier user limits for LINKED persons (share rate_limit_user_window_s;
    # unlinked users keep rate_limit_user_max). Unknown tier falls back to the
    # anonymous max — a typo'd tier must never widen access.
    rate_limit_tier_linked_max: int = 20
    rate_limit_tier_trusted_max: int = 60
    rate_limit_tier_admin_max: int = 1000
    # Calendar-month hard cap across ALL runs, compared against
    # sum(amount_usd) over budget_ledger -- settled rows plus still-live
    # reservations (agent/gating.py). NOT sum(run_traces.cost_usd) any more.
    monthly_budget_usd: float = 50.0
    # C1 atomic admission: estimated per-run reservation, and how long an
    # unsettled reservation keeps counting against the budget (crashed-run
    # reconciliation policy — see agent/ledger.py).
    budget_reserve_usd: float = 0.25
    budget_reservation_ttl_s: float = 600.0

    # Observability
    run_log_path: str = "logs/runs.jsonl"
    # Challenge 3 (data retention): bound what a run trace can carry, so a
    # pathological question/exception can't blow up the JSONL file or the
    # run_traces row. The full question still reaches the LLM — only the
    # persisted/logged copy is cut.
    trace_question_max_chars: int = 2000
    trace_error_max_chars: int = 500
    # Consumed by the Task 7 retention sweeper, not by this module directly.
    trace_retention_days: int = 90
    retention_sweep_interval_s: float = 21600.0

    # These ceilings mirror the `CHECK` constraints on `run_traces.question`
    # and `run_traces.error` in
    # `supabase/migrations/20260727010000_harden_privileges.sql`. Widening
    # either config value past what the DB will accept would make
    # `persist_run_trace` silently swallow the resulting insert failure
    # (`agent/tracelog.py:62-64`) — and since that insert is what the
    # run_traces-based rate limits count, those runs would also stop counting
    # toward them. Reject the config at startup instead of failing silently
    # per-row at runtime.
    @field_validator("trace_question_max_chars")
    @classmethod
    def _trace_question_max_chars_within_db_check(cls, v: int) -> int:
        if v > 2000:
            raise ValueError(
                "trace_question_max_chars must be <= 2000 to match the "
                "run_traces.question CHECK constraint "
                "(20260727010000_harden_privileges.sql)"
            )
        return v

    @field_validator("trace_error_max_chars")
    @classmethod
    def _trace_error_max_chars_within_db_check(cls, v: int) -> int:
        if v > 500:
            raise ValueError(
                "trace_error_max_chars must be <= 500 to match the "
                "run_traces.error CHECK constraint "
                "(20260727010000_harden_privileges.sql)"
            )
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
