"""Environment-driven configuration shared by the MCP server and the agent core."""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Anthropic (agent core only; the MCP server never needs these)
    anthropic_api_key: str = ""
    model_id: str = "claude-sonnet-5"
    max_tokens: int = 16_000
    max_tool_rounds: int = 8
    answer_timeout_s: float = 60.0
    # "adaptive" | "off". Opus 4.7+ runs WITHOUT thinking when the parameter is
    # omitted (unlike Sonnet 5, where adaptive is the default) — so send it
    # explicitly. Set "off" only for models without adaptive support (Haiku 4.5).
    thinking: str = "adaptive"
    # "" (API default, high) | low | medium | high | xhigh | max.
    # Sent as output_config.effort when set; 4.6+ models only.
    effort: str = ""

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

    # MCP transport: unset -> in-memory server in the same process
    mcp_server_url: str = ""
    mcp_http_port: int = 8720

    # Discord adapter (spec §6.5)
    discord_token: str = ""
    discord_dev_guild_id: str = ""  # set -> instant guild-scoped sync; unset -> global (prod)
    discord_db_pool_size: int = 5  # shared pool: admission-gate reads + trace writes

    # Rate limiting & budget kill-switch (spec §6.6), enforced over run_traces
    rate_limit_user_max: int = 5
    rate_limit_user_window_s: float = 600.0  # 10 min
    rate_limit_guild_max: int = 30
    rate_limit_guild_window_s: float = 3600.0  # 1 hour
    monthly_budget_usd: float = 50.0  # P0: sum(cost_usd) across ALL runs, calendar month

    # Observability
    run_log_path: str = "logs/runs.jsonl"


@lru_cache
def get_settings() -> Settings:
    return Settings()
