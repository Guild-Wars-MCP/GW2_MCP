"""Discord adapter (spec §6.5) — a thin discord.py wrapper around the same
AgentCore the REPL uses.

    uv run gw2mcp-discord

Slash commands only (no message-content intent): /gw2 defers ephemerally
(agent runs exceed Discord's 3 s window), passes the admission gate
(rate limits + budget kill-switch, fail-closed), then edits the answer in,
splitting across ephemeral followups past the 2000-char limit. Business
logic lives in gating.py and discord_render.py, both free of discord.py
imports; this module is deliberately just wiring.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field

import discord
from discord import app_commands

from gw2mcp.agent.adapters.discord_render import (
    ABOUT_TEXT,
    ERROR_TEXT,
    gate_message,
    render_answer_chunks,
    render_progress,
)
from gw2mcp.agent.core import AgentCore
from gw2mcp.agent.gating import AdmissionGate, Verdict
from gw2mcp.agent.mcp_client import build_client_factory
from gw2mcp.agent.types import UserContext
from gw2mcp.common.db import LazyPool
from gw2mcp.common.logging import setup_logging
from gw2mcp.common.settings import Settings, get_settings

logger = logging.getLogger(__name__)

# Progress edits are dropped (not queued) inside this window: stale status has
# negative value, and Discord's edit limit is ~5/5s per channel.
PROGRESS_EDIT_MIN_INTERVAL_S = 2.5


class _ProgressEditor:
    """Throttled status edits for one /gw2 interaction. finish() permanently
    disarms it so an in-flight straggler can never overwrite the answer."""

    def __init__(self, interaction) -> None:
        self._interaction = interaction
        self._last_edit = float("-inf")
        self._done = False

    def finish(self) -> None:
        self._done = True

    async def __call__(self, progress) -> None:
        now = time.monotonic()
        if self._done or now - self._last_edit < PROGRESS_EDIT_MIN_INTERVAL_S:
            return
        self._last_edit = now
        content = render_progress(progress)
        if self._done:  # re-check: finish() may have landed while rendering
            return
        try:
            await self._interaction.edit_original_response(content=content)
        except Exception:
            logger.debug("progress edit failed", exc_info=True)


@dataclass
class BotDeps:
    """Everything /ask needs, bundled like mcpserver's ServerDeps."""

    gate: AdmissionGate
    pool: LazyPool
    agent: AgentCore
    settings: Settings
    # One lock per user id, created on demand: serializes a single user's own
    # concurrent /ask calls so one spammer can't race the gate's
    # read-then-decide window (cross-user bursts remain possible; accepted
    # for alpha).
    user_locks: defaultdict[str, asyncio.Lock] = field(
        default_factory=lambda: defaultdict(asyncio.Lock)
    )


async def handle_ask(interaction, question: str, deps: BotDeps) -> None:
    """Orchestration against a duck-typed interaction (.user.id, .guild_id,
    .response.defer, .edit_original_response, .followup.send) so tests use a
    plain fake instead of discord.py objects."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    user_id = str(interaction.user.id)
    guild_id = str(interaction.guild_id) if interaction.guild_id is not None else None
    progress = _ProgressEditor(interaction)
    try:
        async with deps.user_locks[user_id]:
            result = await deps.gate.check(await deps.pool.get(), user_id, guild_id)
            if result.verdict is not Verdict.ALLOW:
                await interaction.edit_original_response(
                    content=gate_message(result.verdict, deps.settings)
                )
                return
            answer = await deps.agent.ask(
                question,
                UserContext(user_id=user_id, guild_id=guild_id, person_id=result.person_id),
                on_progress=progress,
            )

        progress.finish()
        chunks = render_answer_chunks(answer.text, answer.citations)
        await interaction.edit_original_response(content=chunks[0])
        for chunk in chunks[1:]:
            await interaction.followup.send(content=chunk, ephemeral=True)
    except Exception:
        logger.exception("discord /ask handler failed")
        progress.finish()
        try:
            await interaction.edit_original_response(content=ERROR_TEXT)
        except Exception:
            logger.warning("failed to deliver fallback error message")


async def handle_about(interaction) -> None:
    await interaction.response.send_message(ABOUT_TEXT, ephemeral=True)


class GW2CommandTree(app_commands.CommandTree):
    """Backstop for anything escaping a command handler: friendly ephemeral
    message, never a stack trace."""

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.exception("unhandled app command error", exc_info=error)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(ERROR_TEXT, ephemeral=True)
            else:
                await interaction.response.send_message(ERROR_TEXT, ephemeral=True)
        except discord.HTTPException:
            logger.warning("failed to deliver error message")


class GW2Bot(discord.Client):
    def __init__(self, settings: Settings) -> None:
        super().__init__(intents=discord.Intents.default())  # no privileged intents
        self.tree = GW2CommandTree(self)
        self._settings = settings
        # One pool shared by the gate's reads and AgentCore's trace writes:
        # enforcement and accounting degrade together (fail closed).
        pool = LazyPool(settings.database_url, max_size=settings.discord_db_pool_size)
        self._deps = BotDeps(
            gate=AdmissionGate(settings),
            pool=pool,
            agent=AgentCore(settings, build_client_factory(settings), pool=pool),
            settings=settings,
        )
        self._register_commands()

    def _register_commands(self) -> None:
        @self.tree.command(name="gw2", description="Ask a Guild Wars 2 question")
        @app_commands.describe(question="Your GW2 question")
        async def ask(interaction: discord.Interaction, question: str) -> None:
            await handle_ask(interaction, question, self._deps)

        @self.tree.command(name="about", description="About this bot")
        async def about(interaction: discord.Interaction) -> None:
            await handle_about(interaction)

    async def setup_hook(self) -> None:
        await self._deps.pool.get()  # best-effort warm; failure just logs and retries later
        if self._settings.discord_dev_guild_id:
            guild = discord.Object(id=int(self._settings.discord_dev_guild_id))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            logger.info(
                "synced commands to dev guild",
                extra={"data": {"guild_id": self._settings.discord_dev_guild_id}},
            )
        else:
            await self.tree.sync()
            logger.info("synced global commands (may take up to an hour to propagate)")

    async def close(self) -> None:
        await self._deps.agent.aclose()  # no-op on the shared pool (bot owns it)
        await self._deps.pool.aclose()
        await super().close()


def main() -> None:
    setup_logging()
    settings = get_settings()
    if not settings.discord_token:
        raise SystemExit("DISCORD_TOKEN is not set — see .env.example.")
    bot = GW2Bot(settings)
    # log_handler=None: our JSON formatter already owns the root logger.
    bot.run(settings.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
