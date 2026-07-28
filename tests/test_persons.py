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
