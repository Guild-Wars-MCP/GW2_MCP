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
import contextlib
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Callable

import discord
from discord import app_commands

from gw2mcp.agent import ledger
from gw2mcp.agent.adapters.discord_render import (
    ABOUT_TEXT,
    ALREADY_LINKED_TEXT,
    ERROR_TEXT,
    LINK_NOT_CONFIGURED,
    LINK_UNAVAILABLE,
    SETKEY_CLEARED,
    SETKEY_NOT_LINKED,
    SETKEY_SAVED,
    UNLINK_DONE,
    UNLINK_NOT_LINKED,
    WHOAMI_UNLINKED,
    gate_message,
    link_message,
    render_answer_chunks,
    render_progress,
    whoami_message,
)
from gw2mcp.agent.core import AgentCore
from gw2mcp.agent.gating import AdmissionGate, Verdict
from gw2mcp.agent.mcp_client import AgentMcpClient, build_client_factory
from gw2mcp.agent.types import UserContext
from gw2mcp.auth import persons
from gw2mcp.auth.crypto import encrypt_gw2_key
from gw2mcp.auth.linktoken import sign_token
from gw2mcp.auth.workos_link import link_configured
from gw2mcp.common import retention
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
    # Same factory passed to AgentCore. In the in-memory branch it carries an
    # `inmemory_server` attribute (see mcp_client.build_client_factory) that
    # /setkey uses to invalidate that person's cached account data in this
    # process; the HTTP branch has none, and the invalidation call is a no-op.
    client_factory: Callable[[], AgentMcpClient]
    # One lock per user id, created on demand: serializes a single user's own
    # concurrent /ask calls purely for UX (one answer, and one set of
    # progress edits, in flight per user at a time). Admission correctness —
    # including cross-user budget races — comes from gating.check()'s
    # DB-level advisory lock (see gating.py), not from this lock.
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
            if result.reservation_id is not None:
                # ledger.settle swallows its own errors (logs + lets the
                # reservation expire) so a settle failure can never break the
                # answer path below. If ask() raised instead, we never reach
                # here — the reservation simply expires (conservative).
                await ledger.settle(
                    await deps.pool.get(), result.reservation_id, answer.trace.cost_usd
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


async def handle_link(interaction, deps: BotDeps) -> None:
    if not link_configured(deps.settings):
        await interaction.response.send_message(LINK_NOT_CONFIGURED, ephemeral=True)
        return
    pool = await deps.pool.get()
    if pool is None:
        await interaction.response.send_message(LINK_UNAVAILABLE, ephemeral=True)
        return
    user_id = str(interaction.user.id)
    if await persons.resolve_discord(pool, user_id) is not None:
        await interaction.response.send_message(ALREADY_LINKED_TEXT, ephemeral=True)
        return
    s = deps.settings
    display_name = str(getattr(interaction.user, "display_name", None) or user_id)
    state = sign_token(
        s.link_signing_key,
        "link",
        {"discord_id": user_id, "name": display_name},
        now=time.time(),
        ttl_s=s.link_state_ttl_s,
    )
    url = f"{s.public_base_url.rstrip('/')}/link/start?state={state}"
    await interaction.response.send_message(link_message(url), ephemeral=True)


async def handle_unlink(interaction, deps: BotDeps) -> None:
    pool = await deps.pool.get()
    if pool is None:
        await interaction.response.send_message(LINK_UNAVAILABLE, ephemeral=True)
        return
    removed = await persons.unlink_discord(pool, str(interaction.user.id))
    await interaction.response.send_message(
        UNLINK_DONE if removed else UNLINK_NOT_LINKED, ephemeral=True
    )


async def handle_whoami(interaction, deps: BotDeps) -> None:
    pool = await deps.pool.get()
    if pool is None:
        await interaction.response.send_message(LINK_UNAVAILABLE, ephemeral=True)
        return
    person = await persons.resolve_discord(pool, str(interaction.user.id))
    if person is None:
        await interaction.response.send_message(WHOAMI_UNLINKED, ephemeral=True)
        return
    has_key = await persons.has_gw2_key(pool, person.person_id)
    await interaction.response.send_message(whoami_message(person.tier, has_key), ephemeral=True)


async def _invalidate_inprocess_account_cache(deps: BotDeps, person_id: str) -> None:
    """Mirrors account_routes.py's hosted /account/key handler: same-process
    key change must not leave stale account/tokeninfo cache entries behind
    (spec: caching and retention). No-op over the HTTP client-factory branch,
    which has no in-memory server to reach."""
    server = getattr(deps.client_factory, "inmemory_server", None)
    if server is not None:
        mcp_deps = await server._gw2mcp_deps_holder.get()
        mcp_deps.gw2account.invalidate_person(person_id)


async def handle_setkey_submit(interaction, key_text: str, deps: BotDeps) -> None:
    pool = await deps.pool.get()
    if pool is None:
        await interaction.response.send_message(LINK_UNAVAILABLE, ephemeral=True)
        return
    person = await persons.resolve_discord(pool, str(interaction.user.id))
    if person is None:
        await interaction.response.send_message(SETKEY_NOT_LINKED, ephemeral=True)
        return
    key_text = key_text.strip()
    if not key_text:
        await persons.set_gw2_key(pool, person.person_id, None)
        await _invalidate_inprocess_account_cache(deps, person.person_id)
        await interaction.response.send_message(SETKEY_CLEARED, ephemeral=True)
        return
    ciphertext = encrypt_gw2_key(deps.settings.gw2_key_encryption_key, key_text)
    await persons.set_gw2_key(pool, person.person_id, ciphertext)
    await _invalidate_inprocess_account_cache(deps, person.person_id)
    await interaction.response.send_message(SETKEY_SAVED, ephemeral=True)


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
        client_factory = build_client_factory(settings)
        self._deps = BotDeps(
            gate=AdmissionGate(settings),
            pool=pool,
            agent=AgentCore(settings, client_factory, pool=pool),
            settings=settings,
            client_factory=client_factory,
        )
        self._sweep_task: asyncio.Task | None = None
        self._register_commands()

    def _register_commands(self) -> None:
        @self.tree.command(name="gw2", description="Ask a Guild Wars 2 question")
        @app_commands.describe(question="Your GW2 question")
        async def ask(interaction: discord.Interaction, question: str) -> None:
            await handle_ask(interaction, question, self._deps)

        @self.tree.command(name="about", description="About this bot")
        async def about(interaction: discord.Interaction) -> None:
            await handle_about(interaction)

        @self.tree.command(name="link", description="Link your account for higher limits")
        async def link(interaction: discord.Interaction) -> None:
            await handle_link(interaction, self._deps)

        @self.tree.command(
            name="unlink", description="Disconnect Discord from your account (data is kept)"
        )
        async def unlink(interaction: discord.Interaction) -> None:
            await handle_unlink(interaction, self._deps)

        @self.tree.command(name="whoami", description="Show link status and tier")
        async def whoami(interaction: discord.Interaction) -> None:
            await handle_whoami(interaction, self._deps)

        @self.tree.command(name="setkey", description="Store your GW2 API key (encrypted)")
        async def setkey(interaction: discord.Interaction) -> None:
            deps = self._deps
            if not deps.settings.gw2_key_encryption_key:
                await interaction.response.send_message(LINK_NOT_CONFIGURED, ephemeral=True)
                return

            class SetKeyModal(discord.ui.Modal, title="Store GW2 API key"):
                key = discord.ui.TextInput(
                    label="GW2 API key (leave empty to clear)",
                    required=False,
                    style=discord.TextStyle.short,
                )

                async def on_submit(modal_self, modal_interaction: discord.Interaction) -> None:
                    await handle_setkey_submit(modal_interaction, str(modal_self.key.value), deps)

                async def on_error(
                    modal_self, modal_interaction: discord.Interaction, error: Exception
                ) -> None:
                    logger.exception("setkey modal failed", exc_info=error)
                    try:
                        if modal_interaction.response.is_done():
                            await modal_interaction.followup.send(ERROR_TEXT, ephemeral=True)
                        else:
                            await modal_interaction.response.send_message(ERROR_TEXT, ephemeral=True)
                    except discord.HTTPException:
                        logger.warning("failed to deliver setkey error message")

            await interaction.response.send_modal(SetKeyModal())

    async def setup_hook(self) -> None:
        await self._deps.pool.get()  # best-effort warm; failure just logs and retries later
        # Task 7: the only place mcp_tool_calls/run_traces/cache_entries/
        # budget_ledger pruning happens — never inline on a request path.
        self._sweep_task = asyncio.create_task(
            retention.sweep_forever(
                self._deps.pool, self._settings, run_log_path=self._settings.run_log_path
            )
        )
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
        if self._sweep_task is not None:
            self._sweep_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweep_task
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
