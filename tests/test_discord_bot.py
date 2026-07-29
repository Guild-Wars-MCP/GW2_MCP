"""/ask and /about handlers with duck-typed fakes — no gateway, no discord objects."""

from __future__ import annotations

import asyncio
import uuid

import discord

from gw2mcp.agent.adapters import discord_bot
from gw2mcp.agent.adapters.discord_bot import (
    BotDeps,
    handle_about,
    handle_ask,
    handle_link,
    handle_reset,
    handle_setkey,
    handle_unlink,
    handle_whoami,
)
from gw2mcp.agent.adapters.discord_render import (
    ALREADY_LINKED_TEXT,
    DISCORD_MESSAGE_LIMIT,
    ERROR_TEXT,
    LINK_NOT_CONFIGURED,
    LINK_UNAVAILABLE,
    RESET_DONE,
    UNLINK_DONE,
    UNLINK_NOT_LINKED,
    WHOAMI_UNLINKED,
)
from gw2mcp.agent.conversation import ConversationStore
from gw2mcp.agent.gating import GateResult, Verdict
from gw2mcp.agent.types import Answer, Citation, Progress, RunTrace
from gw2mcp.auth.persons import PersonRow

PROGRESS = Progress(
    round_no=1,
    max_rounds=8,
    tool_calls=[("wiki_get_page", {"title": "Skyscale"})],
    pages_read=0,
)


class FakeUser:
    id = 12345
    display_name = "tester"


class FakeResponse:
    def __init__(self) -> None:
        self.deferred_kwargs = None
        self.sent_messages: list[str] = []

    async def defer(self, **kwargs) -> None:
        self.deferred_kwargs = kwargs

    async def send_message(self, content, *, ephemeral: bool = False) -> None:
        self.sent_messages.append(content)


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, **kwargs) -> None:
        self.sent.append(kwargs)


class FakeInteraction:
    def __init__(self, guild_id: int | None = 67890) -> None:
        self.user = FakeUser()
        self.guild_id = guild_id
        self.response = FakeResponse()
        self.followup = FakeFollowup()
        self.edits: list[str] = []

    async def edit_original_response(self, *, content: str) -> None:
        self.edits.append(content)

    @property
    def sent_messages(self) -> list[str]:
        return self.response.sent_messages


class FakeGate:
    def __init__(
        self,
        verdict: Verdict = Verdict.ALLOW,
        person_id: str | None = None,
        tier: str | None = None,
        reservation_id: str | None = "11111111-1111-1111-1111-111111111111",
    ) -> None:
        self.verdict = verdict
        self.person_id = person_id
        self.tier = tier
        # ALLOW results carry a reservation_id in production (gating.py); a
        # denial never does. Only meaningful when verdict is ALLOW.
        self.reservation_id = reservation_id if verdict is Verdict.ALLOW else None
        self.checks: list[tuple] = []

    async def check(self, pool, user_id, guild_id) -> GateResult:
        self.checks.append((user_id, guild_id))
        return GateResult(
            self.verdict,
            person_id=self.person_id,
            tier=self.tier,
            reservation_id=self.reservation_id,
        )


class FakePoolHandle:
    async def get(self):
        return None

    async def aclose(self) -> None:
        pass


class AvailablePoolHandle:
    """pool.get() returns a non-None handle. The persons functions that would
    use it are monkeypatched by these tests, so a sentinel is enough."""

    async def get(self):
        return "pool"

    async def aclose(self) -> None:
        pass


class RecordingSettlePool:
    """Fake asyncpg-like pool: records execute() calls so tests can assert on
    what ledger.settle sends it."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        return "UPDATE 1"


class RecordingPoolHandle:
    def __init__(self, pool) -> None:
        self._pool = pool

    async def get(self):
        return self._pool

    async def aclose(self) -> None:
        pass


def _answer(
    text: str,
    citations: list[Citation] | None = None,
    *,
    error: str | None = None,
    timed_out: bool = False,
) -> Answer:
    return Answer(
        text=text,
        citations=citations or [],
        trace=RunTrace(question="q", model_id="test-model", error=error, timed_out=timed_out),
    )


class FakeAgentCore:
    def __init__(
        self,
        text: str = "The answer.",
        raises: bool = False,
        progress_events: list[Progress] | None = None,
        error: str | None = None,
        timed_out: bool = False,
    ) -> None:
        self._text = text
        self._raises = raises
        self._progress_events = progress_events or []
        self._error = error
        self._timed_out = timed_out
        self.contexts: list = []
        self.prior_turns_seen: list[list] = []
        self.on_progress = None
        self.concurrent = 0
        self.max_concurrent = 0

    async def ask(
        self, question, user_context=None, *, prior_turns=None, on_progress=None
    ) -> Answer:
        if self._raises:
            raise RuntimeError("boom")
        self.contexts.append(user_context)
        self.prior_turns_seen.append(list(prior_turns) if prior_turns is not None else [])
        self.on_progress = on_progress
        if on_progress is not None:
            for event in self._progress_events:
                await on_progress(event)
        self.concurrent += 1
        self.max_concurrent = max(self.max_concurrent, self.concurrent)
        await asyncio.sleep(0.01)
        self.concurrent -= 1
        return _answer(self._text, error=self._error, timed_out=self._timed_out)


def _http_client_factory():
    """Stand-in for build_client_factory's HTTP branch."""

    def factory():
        raise NotImplementedError("not used in these tests")

    return factory


def _conv_store(settings) -> ConversationStore:
    return ConversationStore(
        ttl_s=settings.conversation_ttl_s,
        max_turns=settings.conversation_max_turns,
        answer_max_chars=settings.conversation_answer_max_chars,
    )


def _deps(
    settings, gate=None, agent=None, pool=None, client_factory=None, conversations=None
) -> BotDeps:
    return BotDeps(
        gate=gate or FakeGate(),
        pool=pool or FakePoolHandle(),
        agent=agent or FakeAgentCore(),
        settings=settings,
        client_factory=client_factory or _http_client_factory(),
        conversations=conversations or _conv_store(settings),
    )


def _configured(settings):
    settings.workos_client_id = "c"
    settings.workos_api_key = "k"
    settings.public_base_url = "https://gw2.example.com"
    settings.link_signing_key = "sk"
    return settings


def test_gw2_command_question_is_length_bounded():
    """Task 19: /gw2's `question` parameter must be declared
    app_commands.Range[str, 1, 500] so discord.py enforces the bound
    client- and gateway-side (before handle_ask ever runs). This file
    otherwise tests handlers against duck-typed fakes with no discord.py
    objects at all — but a length bound is metadata discord.py's Range
    transformer attaches only once a command is actually registered on a
    real CommandTree, so there's no fake-object way to observe it.

    GW2Bot._register_commands is called unbound against a bare stand-in
    exposing just the .tree/._deps it touches, rather than constructing a
    full GW2Bot: GW2Bot.__init__ builds the real in-memory MCP server via
    build_client_factory (which calls get_settings(), reading real
    environment/.env config) — heavier and less hermetic than this test
    needs just to inspect one parameter's registered bounds.
    """
    client = discord.Client(intents=discord.Intents.default())

    class _BotStub:
        pass

    stub = _BotStub()
    stub.tree = discord_bot.GW2CommandTree(client)
    stub._deps = None  # never touched at registration time, only inside handlers
    discord_bot.GW2Bot._register_commands(stub)

    command = stub.tree.get_command("gw2")
    assert command is not None
    (question_param,) = command.parameters

    assert question_param.name == "question"
    assert question_param.type is discord.AppCommandOptionType.string
    assert question_param.min_value == 1
    assert question_param.max_value == 500


async def test_ask_defers_ephemeral_and_answers(settings):
    interaction = FakeInteraction()
    agent = FakeAgentCore()
    await handle_ask(interaction, "what is a quaggan?", _deps(settings, agent=agent))

    assert interaction.response.deferred_kwargs["ephemeral"] is True
    assert interaction.edits == ["The answer."]
    assert interaction.followup.sent == []
    ctx = agent.contexts[0]
    assert ctx.user_id == "12345"
    assert ctx.guild_id == "67890"


async def test_person_id_flows_from_gate_to_user_context(settings):
    interaction = FakeInteraction()
    agent = FakeAgentCore()
    gate = FakeGate(person_id="pid-1", tier="linked")
    await handle_ask(interaction, "what is a quaggan?", _deps(settings, gate=gate, agent=agent))

    ctx = agent.contexts[0]
    assert ctx.person_id == "pid-1"


async def test_ask_without_linked_person_passes_none(settings):
    interaction = FakeInteraction()
    agent = FakeAgentCore()
    await handle_ask(interaction, "q", _deps(settings, agent=agent))
    assert agent.contexts[0].person_id is None


async def test_ask_in_dm_passes_none_guild(settings):
    interaction = FakeInteraction(guild_id=None)
    agent = FakeAgentCore()
    await handle_ask(interaction, "q", _deps(settings, agent=agent))
    assert agent.contexts[0].guild_id is None


async def test_gate_denial_skips_agent(settings):
    interaction = FakeInteraction()
    agent = FakeAgentCore()
    deps = _deps(settings, gate=FakeGate(Verdict.USER_RATE_LIMITED), agent=agent)
    await handle_ask(interaction, "q", deps)

    assert agent.contexts == []
    assert len(interaction.edits) == 1
    assert "Slow down" in interaction.edits[0]


async def test_followup_passes_prior_turns(settings):
    agent = FakeAgentCore(text="First answer.")
    deps = _deps(settings, agent=agent)
    await handle_ask(FakeInteraction(), "first question", deps)
    await handle_ask(FakeInteraction(), "follow-up", deps)
    assert agent.prior_turns_seen[0] == []
    assert agent.prior_turns_seen[1] == [("first question", "First answer.")]


async def test_dm_and_guild_sessions_are_separate(settings):
    agent = FakeAgentCore()
    deps = _deps(settings, agent=agent)
    await handle_ask(FakeInteraction(), "guild question", deps)
    await handle_ask(FakeInteraction(guild_id=None), "dm question", deps)
    assert agent.prior_turns_seen[1] == []  # DM never sees the guild session


async def test_unclean_answer_not_stored(settings):
    agent = FakeAgentCore(text="partial", timed_out=True)
    deps = _deps(settings, agent=agent)
    await handle_ask(FakeInteraction(), "q1", deps)
    await handle_ask(FakeInteraction(), "q2", deps)
    assert agent.prior_turns_seen[1] == []


async def test_gate_denial_leaves_session_untouched(settings):
    store = _conv_store(settings)
    agent = FakeAgentCore()
    await handle_ask(
        FakeInteraction(), "q1", _deps(settings, agent=agent, conversations=store)
    )
    denied = _deps(
        settings,
        gate=FakeGate(verdict=Verdict.BUDGET_EXCEEDED),
        agent=agent,
        conversations=store,
    )
    await handle_ask(FakeInteraction(), "q2", denied)
    assert len(agent.prior_turns_seen) == 1  # agent never called on denial
    assert store.get("12345:67890") == [("q1", "The answer.")]


async def test_raising_store_append_does_not_break_answer(settings):
    class BoomStore(ConversationStore):
        def append(self, key, question, answer):
            raise RuntimeError("boom")

    deps = _deps(
        settings,
        conversations=BoomStore(ttl_s=1800.0, max_turns=5, answer_max_chars=4000),
    )
    inter = FakeInteraction()
    await handle_ask(inter, "q", deps)
    assert any("The answer." in e for e in inter.edits)
    assert ERROR_TEXT not in inter.edits


async def test_long_answer_splits_into_followups(settings):
    long_text = "\n\n".join("word " * 100 for _ in range(12))
    agent = FakeAgentCore(text=long_text)
    interaction = FakeInteraction()
    await handle_ask(interaction, "q", _deps(settings, agent=agent))

    assert len(interaction.edits) == 1
    assert interaction.followup.sent, "long answers continue in followups"
    for call in interaction.followup.sent:
        assert call["ephemeral"] is True
        assert len(call["content"]) <= DISCORD_MESSAGE_LIMIT


async def test_progress_edit_precedes_answer(settings):
    agent = FakeAgentCore(progress_events=[PROGRESS])
    interaction = FakeInteraction()
    await handle_ask(interaction, "q", _deps(settings, agent=agent))

    assert len(interaction.edits) == 2
    assert interaction.edits[0].startswith("🔍 Researching…")
    assert interaction.edits[1] == "The answer."


async def test_progress_edits_throttled(settings):
    # Two events back-to-back: the second falls inside the 2.5s window and is
    # dropped, not queued.
    agent = FakeAgentCore(progress_events=[PROGRESS, PROGRESS])
    interaction = FakeInteraction()
    await handle_ask(interaction, "q", _deps(settings, agent=agent))

    assert len(interaction.edits) == 2  # one progress + the answer


async def test_no_progress_edit_after_answer(settings):
    # A callback firing after the run is done (defensive: nothing should call
    # it, but an in-flight straggler must never overwrite the answer).
    agent = FakeAgentCore()
    interaction = FakeInteraction()
    await handle_ask(interaction, "q", _deps(settings, agent=agent))
    assert interaction.edits == ["The answer."]

    await agent.on_progress(PROGRESS)
    assert interaction.edits == ["The answer."]


async def test_progress_edit_failure_never_breaks_answer(settings):
    class FlakyInteraction(FakeInteraction):
        async def edit_original_response(self, *, content: str) -> None:
            if content.startswith("🔍"):
                raise RuntimeError("discord hiccup")
            await super().edit_original_response(content=content)

    agent = FakeAgentCore(progress_events=[PROGRESS])
    interaction = FlakyInteraction()
    await handle_ask(interaction, "q", _deps(settings, agent=agent))

    assert interaction.edits == ["The answer."]


async def test_agent_failure_yields_friendly_error(settings):
    interaction = FakeInteraction()
    await handle_ask(interaction, "q", _deps(settings, agent=FakeAgentCore(raises=True)))
    assert interaction.edits == [ERROR_TEXT]


async def test_successful_ask_settles_reservation(settings):
    interaction = FakeInteraction()
    agent = FakeAgentCore()
    settle_pool = RecordingSettlePool()
    rid = "22222222-2222-2222-2222-222222222222"
    gate = FakeGate(reservation_id=rid)
    deps = _deps(settings, gate=gate, agent=agent, pool=RecordingPoolHandle(settle_pool))
    await handle_ask(interaction, "q", deps)

    assert len(settle_pool.calls) == 1
    sql, args = settle_pool.calls[0]
    assert "update budget_ledger" in sql
    assert args[0] == uuid.UUID(rid)


async def test_same_user_serialized_different_users_concurrent(settings):
    # Same user: the per-user lock serializes the gate+ask critical section.
    agent = FakeAgentCore()
    deps = _deps(settings, agent=agent)
    await asyncio.gather(
        handle_ask(FakeInteraction(), "q1", deps),
        handle_ask(FakeInteraction(), "q2", deps),
    )
    assert agent.max_concurrent == 1

    # Different users: no cross-user serialization. This is no longer the
    # line protecting the budget cap from a race — that correctness now
    # comes from gating.check()'s advisory-locked reservation transaction
    # (see gating.py), which serializes admission at the DB level across
    # coroutines *and* processes. The per-user lock here only exists to
    # collapse one spammy user's own concurrent /ask calls.
    agent2 = FakeAgentCore()
    deps2 = _deps(settings, agent=agent2)

    class OtherUser(FakeInteraction):
        def __init__(self):
            super().__init__()
            self.user = type("U", (), {"id": 99999})()

    await asyncio.gather(
        handle_ask(FakeInteraction(), "q1", deps2),
        handle_ask(OtherUser(), "q2", deps2),
    )
    assert agent2.max_concurrent == 2


async def test_about_is_ephemeral_with_attribution():
    sent: list[dict] = []

    class AboutResponse:
        async def send_message(self, content, *, ephemeral):
            sent.append({"content": content, "ephemeral": ephemeral})

    interaction = type("I", (), {"response": AboutResponse()})()
    await handle_about(interaction)

    assert len(sent) == 1
    assert sent[0]["ephemeral"] is True
    assert "GFDL" in sent[0]["content"]
    assert "Not affiliated" in sent[0]["content"]


# --- /link ---------------------------------------------------------------


async def test_link_unconfigured(settings):
    interaction = FakeInteraction()
    await handle_link(interaction, _deps(settings))
    assert interaction.sent_messages[-1] == LINK_NOT_CONFIGURED


async def test_link_pool_unavailable(settings):
    _configured(settings)
    interaction = FakeInteraction()
    await handle_link(interaction, _deps(settings, pool=FakePoolHandle()))
    assert interaction.sent_messages[-1] == LINK_UNAVAILABLE


async def test_link_produces_signed_url(settings, monkeypatch):
    _configured(settings)

    async def no_person(pool, discord_user_id):
        return None

    monkeypatch.setattr(discord_bot.persons, "resolve_discord", no_person)
    interaction = FakeInteraction()
    await handle_link(interaction, _deps(settings, pool=AvailablePoolHandle()))
    msg = interaction.sent_messages[-1]
    assert "https://gw2.example.com/link/start?state=" in msg

    # Extract and verify the state token
    import time
    import re
    from gw2mcp.auth.linktoken import verify_token

    # Extract state from URL
    match = re.search(r"state=([^)]+?)(?:\s|$)", msg)
    assert match is not None
    state_token = match.group(1)

    data = verify_token("sk", "link", state_token, now=time.time())
    assert data == {"discord_id": "12345", "name": "tester"}


async def test_link_already_linked(settings, monkeypatch):
    _configured(settings)

    async def already(pool, discord_user_id):
        return PersonRow(person_id="00000000-0000-0000-0000-000000000001", tier="linked")

    monkeypatch.setattr(discord_bot.persons, "resolve_discord", already)
    interaction = FakeInteraction()
    await handle_link(interaction, _deps(settings, pool=AvailablePoolHandle()))
    assert interaction.sent_messages[-1] == ALREADY_LINKED_TEXT


# --- /unlink ---------------------------------------------------------------


async def test_unlink_done(settings, monkeypatch):
    async def removed(pool, discord_user_id):
        return True

    monkeypatch.setattr(discord_bot.persons, "unlink_discord", removed)
    interaction = FakeInteraction()
    await handle_unlink(interaction, _deps(settings, pool=AvailablePoolHandle()))
    assert interaction.sent_messages[-1] == UNLINK_DONE


async def test_unlink_not_linked(settings, monkeypatch):
    async def not_removed(pool, discord_user_id):
        return False

    monkeypatch.setattr(discord_bot.persons, "unlink_discord", not_removed)
    interaction = FakeInteraction()
    await handle_unlink(interaction, _deps(settings, pool=AvailablePoolHandle()))
    assert interaction.sent_messages[-1] == UNLINK_NOT_LINKED


async def test_unlink_pool_unavailable(settings):
    interaction = FakeInteraction()
    await handle_unlink(interaction, _deps(settings, pool=FakePoolHandle()))
    assert interaction.sent_messages[-1] == LINK_UNAVAILABLE


# --- /whoami ---------------------------------------------------------------


async def test_whoami_linked_shows_tier_and_key_status(settings, monkeypatch):
    async def linked(pool, discord_user_id):
        return PersonRow(person_id="00000000-0000-0000-0000-000000000001", tier="linked")

    async def no_key(pool, person_id):
        return False

    monkeypatch.setattr(discord_bot.persons, "resolve_discord", linked)
    monkeypatch.setattr(discord_bot.persons, "has_gw2_key", no_key)
    interaction = FakeInteraction()
    await handle_whoami(interaction, _deps(settings, pool=AvailablePoolHandle()))
    msg = interaction.sent_messages[-1]
    assert "linked" in msg
    assert "no GW2 API key" in msg


async def test_whoami_unlinked(settings, monkeypatch):
    async def unlinked(pool, discord_user_id):
        return None

    monkeypatch.setattr(discord_bot.persons, "resolve_discord", unlinked)
    interaction = FakeInteraction()
    await handle_whoami(interaction, _deps(settings, pool=AvailablePoolHandle()))
    assert interaction.sent_messages[-1] == WHOAMI_UNLINKED


async def test_whoami_pool_unavailable(settings):
    interaction = FakeInteraction()
    await handle_whoami(interaction, _deps(settings, pool=FakePoolHandle()))
    assert interaction.sent_messages[-1] == LINK_UNAVAILABLE


# --- /setkey (retired: points at /account) ----------------------------------


async def test_setkey_points_at_account_when_configured(settings):
    settings.public_base_url = "https://gw2.example.com"
    interaction = FakeInteraction()
    await handle_setkey(interaction, _deps(settings))
    msg = interaction.sent_messages[-1]
    assert "https://gw2.example.com/account" in msg
    assert "Discord never processes" in msg


async def test_setkey_unconfigured(settings):
    interaction = FakeInteraction()
    await handle_setkey(interaction, _deps(settings))
    assert interaction.sent_messages[-1] == LINK_NOT_CONFIGURED


# --- /reset ----------------------------------------------------------------


async def test_reset_clears_session(settings):
    store = _conv_store(settings)
    agent = FakeAgentCore()
    deps = _deps(settings, agent=agent, conversations=store)
    await handle_ask(FakeInteraction(), "q1", deps)
    inter = FakeInteraction()
    await handle_reset(inter, deps)
    assert inter.sent_messages == [RESET_DONE]
    await handle_ask(FakeInteraction(), "q2", deps)
    assert agent.prior_turns_seen[-1] == []


async def test_reset_without_session_is_idempotent(settings):
    inter = FakeInteraction()
    await handle_reset(inter, _deps(settings))
    assert inter.sent_messages == [RESET_DONE]


async def test_reset_is_ephemeral(settings):
    captured = {}

    class ResetResponse(FakeResponse):
        async def send_message(self, content, *, ephemeral: bool = False) -> None:
            captured["ephemeral"] = ephemeral
            await super().send_message(content, ephemeral=ephemeral)

    inter = FakeInteraction()
    inter.response = ResetResponse()
    await handle_reset(inter, _deps(settings))
    assert captured["ephemeral"] is True
