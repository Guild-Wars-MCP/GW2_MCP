"""Persons repo: get-or-create, resolve, link transaction outcomes, key storage."""

from __future__ import annotations

import contextlib
import uuid
from decimal import Decimal

import asyncpg

from gw2mcp.auth.persons import (
    LinkOutcome,
    PersonRow,
    delete_person_data,
    get_by_workos_id,
    get_gw2_key,
    get_or_create_by_workos_id,
    has_discord_link,
    has_gw2_key,
    link_discord,
    resolve_discord,
    set_gw2_key,
    unlink_discord,
)

PID = uuid.uuid4()


class FakeConn:
    """Scripted fetchrow results, recorded execute calls, unique-violation on cue."""

    def __init__(self, rows: list, raise_unique_on_insert: bool = False):
        self.rows = list(rows)
        self.raise_unique = raise_unique_on_insert
        self.executed: list[tuple] = []

    async def fetchrow(self, query, *args):
        self.executed.append((query, args))
        return self.rows.pop(0)

    async def execute(self, query, *args):
        self.executed.append((query, args))
        if self.raise_unique and "insert into identities" in query:
            raise asyncpg.UniqueViolationError("duplicate")
        return "DELETE 1"

    def transaction(self):
        return contextlib.nullcontext()


class FakePool(FakeConn):
    @contextlib.asynccontextmanager
    async def acquire(self):
        yield self


async def test_get_or_create_returns_person_row():
    pool = FakePool(rows=[{"person_id": PID, "tier": "linked"}])
    row = await get_or_create_by_workos_id(pool, "user_01ABC")
    assert row == PersonRow(person_id=str(PID), tier="linked")
    assert pool.executed[0][1] == ("user_01ABC",)


async def test_get_by_workos_id_returns_row():
    pool = FakePool(rows=[{"person_id": PID, "tier": "linked"}])
    row = await get_by_workos_id(pool, "user_01ABC")
    assert row == PersonRow(person_id=str(PID), tier="linked")
    assert pool.executed[0][1] == ("user_01ABC",)


async def test_get_by_workos_id_returns_none():
    pool = FakePool(rows=[None])
    assert await get_by_workos_id(pool, "user_01ABC") is None


async def test_resolve_discord_hit_and_miss():
    pool = FakePool(rows=[{"person_id": PID, "tier": "trusted"}])
    assert await resolve_discord(pool, "555") == PersonRow(person_id=str(PID), tier="trusted")
    pool = FakePool(rows=[None])
    assert await resolve_discord(pool, "555") is None


async def test_link_discord_fresh_link():
    # script: upsert person -> row, existing identity check -> None, insert -> ok
    pool = FakePool(rows=[{"person_id": PID, "tier": "linked"}, None])
    assert await link_discord(pool, "555", "user_01ABC") is LinkOutcome.LINKED


async def test_link_discord_already_linked():
    pool = FakePool(rows=[{"person_id": PID, "tier": "linked"}, {"person_id": PID}])
    assert await link_discord(pool, "555", "user_01ABC") is LinkOutcome.ALREADY_LINKED


async def test_link_discord_person_has_other_discord():
    pool = FakePool(rows=[{"person_id": PID, "tier": "linked"}, None], raise_unique_on_insert=True)
    assert await link_discord(pool, "555", "user_01ABC") is LinkOutcome.PERSON_HAS_OTHER_DISCORD


async def test_unlink_true_then_false():
    pool = FakePool(rows=[])
    assert await unlink_discord(pool, "555") is True  # "DELETE 1"

    class NoRowPool(FakePool):
        async def execute(self, query, *args):
            return "DELETE 0"

    assert await unlink_discord(NoRowPool(rows=[]), "555") is False


async def test_set_and_has_gw2_key():
    pool = FakePool(rows=[{"has_key": True}])
    await set_gw2_key(pool, str(PID), b"ciphertext")
    assert any(b"ciphertext" in args for _, args in pool.executed if args)
    assert await has_gw2_key(pool, str(PID)) is True


async def test_has_discord_link_true():
    pool = FakePool(rows=[{"one": 1}])
    assert await has_discord_link(pool, str(PID)) is True


async def test_has_discord_link_false():
    pool = FakePool(rows=[None])
    assert await has_discord_link(pool, str(PID)) is False


async def test_get_gw2_key_returns_ciphertext():
    pool = FakePool(rows=[{"ciphertext": b"blob"}])
    assert await get_gw2_key(pool, str(PID)) == b"blob"


async def test_get_gw2_key_missing_person_or_key():
    pool = FakePool(rows=[None])
    assert await get_gw2_key(pool, str(PID)) is None


class StatefulFakePool:
    """Dict-backed fake modeling `persons`, `identities`, `run_traces`, and
    `mcp_tool_calls` well enough to exercise unlink_discord's and
    delete_person_data's real post-state. Unlike FakePool above (which
    replays a scripted list of rows), this one actually holds state across
    calls — matched against the exact SQL strings persons.py issues — so a
    test can act, then separately query, and see the fake's memory of prior
    calls.

    `acquire()`/`transaction()` mirror test_gating.py's FakeConn/FakePool
    shape (pool.acquire() and conn.transaction() are both async context
    managers, and this fake plays both roles at once). `calls` records every
    fetchrow/execute (query, args) in issue order so a test can assert
    statement ordering *within* a transaction, not just end state.
    """

    def __init__(
        self,
        persons: dict[str, bytes | None] | None = None,
        identities: dict[str, str] | None = None,
        run_traces: list[dict] | None = None,
        mcp_tool_calls: list[dict] | None = None,
    ):
        self._persons = dict(persons or {})  # person_id (str) -> ciphertext | None
        self._identities = dict(identities or {})  # discord external_id -> person_id (str)
        self._run_traces = [dict(row) for row in (run_traces or [])]
        self._mcp_tool_calls = [dict(row) for row in (mcp_tool_calls or [])]
        self.calls: list[tuple[str, tuple]] = []

    def transaction(self):
        return contextlib.nullcontext()

    @contextlib.asynccontextmanager
    async def acquire(self):
        yield self

    async def fetchrow(self, query, *args):
        self.calls.append((query, args))
        if "select gw2_api_key_ciphertext as ciphertext from persons where person_id" in query:
            (person_id,) = args
            pid = str(person_id)
            return {"ciphertext": self._persons[pid]} if pid in self._persons else None
        if (
            "select gw2_api_key_ciphertext is not null as has_key from persons"
            " where person_id" in query
        ):
            (person_id,) = args
            pid = str(person_id)
            return {"has_key": self._persons.get(pid) is not None}
        if "select 1 as one from identities where provider = 'discord' and person_id" in query:
            (person_id,) = args
            pid = str(person_id)
            return {"one": 1} if pid in self._identities.values() else None
        raise AssertionError(f"StatefulFakePool: unhandled fetchrow query: {query!r}")

    async def execute(self, query, *args):
        self.calls.append((query, args))
        if "update persons set gw2_api_key_ciphertext" in query:
            person_id, ciphertext = args
            self._persons[str(person_id)] = ciphertext
            return "UPDATE 1"
        if "delete from identities where provider = 'discord' and external_id" in query:
            (external_id,) = args
            if external_id in self._identities:
                del self._identities[external_id]
                return "DELETE 1"
            return "DELETE 0"
        if "update run_traces set person_id = null" in query:
            (person_id,) = args
            pid = str(person_id)
            matched = 0
            for row in self._run_traces:
                if row.get("person_id") == pid:
                    row["person_id"] = None
                    row["user_id"] = None
                    row["guild_id"] = None
                    row["question"] = "[deleted]"
                    matched += 1
            return f"UPDATE {matched}"
        if "delete from mcp_tool_calls where person_id" in query:
            (person_id,) = args
            pid = str(person_id)
            before = len(self._mcp_tool_calls)
            self._mcp_tool_calls = [
                row for row in self._mcp_tool_calls if row.get("person_id") != pid
            ]
            return f"DELETE {before - len(self._mcp_tool_calls)}"
        if "delete from persons where person_id" in query:
            (person_id,) = args
            pid = str(person_id)
            if pid not in self._persons:
                return "DELETE 0"
            del self._persons[pid]
            # Mirror migration 20260724000000 line 20's `on delete cascade`
            # FK: deleting a persons row drops its identities rows too.
            self._identities = {
                ext_id: owner for ext_id, owner in self._identities.items() if owner != pid
            }
            return "DELETE 1"
        raise AssertionError(f"StatefulFakePool: unhandled execute query: {query!r}")


def _seeded_pool() -> tuple[StatefulFakePool, str, str]:
    """Two persons, each with a discord identity, neither with a key yet."""
    person_a = str(uuid.uuid4())
    person_b = str(uuid.uuid4())
    pool = StatefulFakePool(
        persons={person_a: None, person_b: None},
        identities={"discord-a": person_a, "discord-b": person_b},
    )
    return pool, person_a, person_b


async def test_unlink_discord_removes_identity_but_keeps_person_and_key():
    """unlink_discord deletes only the identities row (persons.py:88-93):
    documents that the person row and stored GW2 key survive — /unlink is a
    disconnect, not an account/data delete (see README + Discord copy)."""
    pool, person_a, _ = _seeded_pool()
    await set_gw2_key(pool, person_a, b"ciphertext-a")

    assert await unlink_discord(pool, "discord-a") is True

    assert await has_discord_link(pool, person_a) is False
    assert await get_gw2_key(pool, person_a) == b"ciphertext-a"


async def test_unlink_discord_second_call_is_idempotent():
    pool, person_a, _ = _seeded_pool()
    assert await unlink_discord(pool, "discord-a") is True
    assert await unlink_discord(pool, "discord-a") is False


async def test_unlink_discord_does_not_touch_other_users_rows():
    pool, person_a, person_b = _seeded_pool()
    await set_gw2_key(pool, person_a, b"ciphertext-a")
    await set_gw2_key(pool, person_b, b"ciphertext-b")

    assert await unlink_discord(pool, "discord-b") is True

    assert await has_discord_link(pool, person_a) is True
    assert await get_gw2_key(pool, person_a) == b"ciphertext-a"
    assert await get_gw2_key(pool, person_b) == b"ciphertext-b"


def _seeded_pool_for_deletion() -> tuple[StatefulFakePool, str, str]:
    """Two persons, each with a discord identity, a stored key, a run_traces
    row, and a mcp_tool_calls row — enough surface area to prove
    delete_person_data clears exactly one person's data and nothing else's."""
    person_a = str(uuid.uuid4())
    person_b = str(uuid.uuid4())
    pool = StatefulFakePool(
        persons={person_a: b"key-a", person_b: b"key-b"},
        identities={"discord-a": person_a, "discord-b": person_b},
        run_traces=[
            {
                "person_id": person_a,
                "user_id": "user-a",
                "guild_id": "guild-a",
                "question": "how do I craft an ascended trinket?",
                "cost_usd": Decimal("0.042000"),
            },
            {
                "person_id": person_b,
                "user_id": "user-b",
                "guild_id": "guild-b",
                "question": "what's the price of a mystic clover?",
                "cost_usd": Decimal("0.017500"),
            },
        ],
        mcp_tool_calls=[
            {"person_id": person_a, "tool": "my_wallet"},
            {"person_id": person_b, "tool": "my_bank"},
        ],
    )
    return pool, person_a, person_b


async def test_delete_person_data_anonymizes_traces_but_preserves_cost():
    pool, person_a, _ = _seeded_pool_for_deletion()

    assert await delete_person_data(pool, person_a) is True

    trace_a = pool._run_traces[0]
    assert trace_a["person_id"] is None
    assert trace_a["user_id"] is None
    assert trace_a["guild_id"] is None
    assert trace_a["question"] == "[deleted]"
    assert trace_a["cost_usd"] == Decimal("0.042000")  # budget sum stays accurate


async def test_delete_person_data_deletes_tool_call_telemetry():
    pool, person_a, _ = _seeded_pool_for_deletion()

    await delete_person_data(pool, person_a)

    assert not any(row["person_id"] == person_a for row in pool._mcp_tool_calls)


async def test_delete_person_data_deletes_person_and_cascades_identities():
    pool, person_a, _ = _seeded_pool_for_deletion()

    await delete_person_data(pool, person_a)

    assert person_a not in pool._persons
    assert "discord-a" not in pool._identities


async def test_delete_person_data_second_call_is_idempotent():
    pool, person_a, _ = _seeded_pool_for_deletion()

    assert await delete_person_data(pool, person_a) is True
    assert await delete_person_data(pool, person_a) is False


async def test_delete_person_data_does_not_touch_other_persons_rows():
    pool, person_a, person_b = _seeded_pool_for_deletion()

    await delete_person_data(pool, person_a)

    trace_b = pool._run_traces[1]
    assert trace_b["person_id"] == person_b
    assert trace_b["user_id"] == "user-b"
    assert trace_b["guild_id"] == "guild-b"
    assert trace_b["question"] == "what's the price of a mystic clover?"
    assert trace_b["cost_usd"] == Decimal("0.017500")
    assert any(row["person_id"] == person_b for row in pool._mcp_tool_calls)
    assert person_b in pool._persons
    assert pool._identities["discord-b"] == person_b


async def test_delete_person_data_orders_anonymize_then_tool_calls_then_person_last():
    """Cascade must not fire before anonymization/deletion of dependents is
    decided — delete_person_data deletes the person row last within its
    transaction (persons.py's delete_person_data docstring)."""
    pool, person_a, _ = _seeded_pool_for_deletion()

    await delete_person_data(pool, person_a)

    queries = [query for query, _ in pool.calls]
    assert len(queries) == 3
    assert "update run_traces set person_id = null" in queries[0]
    assert "delete from mcp_tool_calls where person_id" in queries[1]
    assert "delete from persons where person_id" in queries[2]
