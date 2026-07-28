"""Persons repo: get-or-create, resolve, link transaction outcomes, key storage."""

from __future__ import annotations

import contextlib
import uuid

import asyncpg

from gw2mcp.auth.persons import (
    LinkOutcome,
    PersonRow,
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
    """Dict-backed fake modeling `persons` and `identities` well enough to
    exercise unlink_discord's real post-state. Unlike FakePool above (which
    replays a scripted list of rows), this one actually holds state across
    calls — matched against the exact SQL strings persons.py issues — so a
    test can act, then separately query, and see the fake's memory of prior
    calls.
    """

    def __init__(
        self,
        persons: dict[str, bytes | None] | None = None,
        identities: dict[str, str] | None = None,
    ):
        self._persons = dict(persons or {})  # person_id (str) -> ciphertext | None
        self._identities = dict(identities or {})  # discord external_id -> person_id (str)

    def transaction(self):
        return contextlib.nullcontext()

    @contextlib.asynccontextmanager
    async def acquire(self):
        yield self

    async def fetchrow(self, query, *args):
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
