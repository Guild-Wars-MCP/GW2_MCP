"""System-of-record queries for unified identity (persons + identities).

Stateless module functions taking the pool per call, like AdmissionGate.
link_discord runs in one transaction — the spec's "no partial writes" rule.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import Enum

import asyncpg


@dataclass(frozen=True)
class PersonRow:
    person_id: str
    tier: str


class LinkOutcome(Enum):
    LINKED = "linked"
    ALREADY_LINKED = "already_linked"
    PERSON_HAS_OTHER_DISCORD = "person_has_other_discord"


_UPSERT_PERSON = """
insert into persons (workos_user_id) values ($1)
on conflict (workos_user_id) do update set workos_user_id = excluded.workos_user_id
returning person_id, tier
"""

_RESOLVE_DISCORD = """
select p.person_id, p.tier from identities i
join persons p using (person_id)
where i.provider = 'discord' and i.external_id = $1
"""

_SELECT_BY_WORKOS = "select person_id, tier from persons where workos_user_id = $1"


async def get_or_create_by_workos_id(pool, workos_user_id: str) -> PersonRow:
    row = await pool.fetchrow(_UPSERT_PERSON, workos_user_id)
    return PersonRow(person_id=str(row["person_id"]), tier=row["tier"])


async def get_by_workos_id(pool, workos_user_id: str) -> PersonRow | None:
    """SELECT-only lookup so the common case (returning caller) never touches
    the upsert's write path — get_or_create_by_workos_id is the fallback for
    a sub's first-ever call."""
    row = await pool.fetchrow(_SELECT_BY_WORKOS, workos_user_id)
    if row is None:
        return None
    return PersonRow(person_id=str(row["person_id"]), tier=row["tier"])


async def resolve_discord(pool, discord_user_id: str) -> PersonRow | None:
    row = await pool.fetchrow(_RESOLVE_DISCORD, discord_user_id)
    if row is None:
        return None
    return PersonRow(person_id=str(row["person_id"]), tier=row["tier"])


async def link_discord(pool, discord_user_id: str, workos_user_id: str) -> LinkOutcome:
    async with pool.acquire() as conn:
        async with conn.transaction():
            person = await conn.fetchrow(_UPSERT_PERSON, workos_user_id)
            existing = await conn.fetchrow(
                "select person_id from identities where provider = 'discord' and external_id = $1",
                discord_user_id,
            )
            if existing is not None:
                return LinkOutcome.ALREADY_LINKED
            try:
                async with conn.transaction():  # savepoint — rolls back just the insert
                    await conn.execute(
                        "insert into identities (provider, external_id, person_id)"
                        " values ('discord', $1, $2)",
                        discord_user_id,
                        person["person_id"],
                    )
            except asyncpg.UniqueViolationError:
                return LinkOutcome.PERSON_HAS_OTHER_DISCORD
            return LinkOutcome.LINKED


async def unlink_discord(pool, discord_user_id: str) -> bool:
    status = await pool.execute(
        "delete from identities where provider = 'discord' and external_id = $1",
        discord_user_id,
    )
    return status == "DELETE 1"


async def set_gw2_key(pool, person_id: str, ciphertext: bytes | None) -> None:
    await pool.execute(
        "update persons set gw2_api_key_ciphertext = $2 where person_id = $1",
        uuid.UUID(person_id),
        ciphertext,
    )


async def get_gw2_key(pool, person_id: str) -> bytes | None:
    row = await pool.fetchrow(
        "select gw2_api_key_ciphertext as ciphertext from persons where person_id = $1",
        uuid.UUID(person_id),
    )
    return row["ciphertext"] if row else None


async def has_gw2_key(pool, person_id: str) -> bool:
    row = await pool.fetchrow(
        "select gw2_api_key_ciphertext is not null as has_key from persons where person_id = $1",
        uuid.UUID(person_id),
    )
    return bool(row and row["has_key"])


async def has_discord_link(pool, person_id: str) -> bool:
    row = await pool.fetchrow(
        "select 1 as one from identities where provider = 'discord' and person_id = $1",
        uuid.UUID(person_id),
    )
    return row is not None


async def delete_person_data(pool, person_id: str) -> bool:
    """Full account-data deletion (credible-challenge C2). One transaction:
    captures the person's linked Discord id(s) first (the persons DELETE
    below cascades identities away); anonymizes run_traces rows in place --
    both rows already keyed by person_id and pre-link rows (person_id null,
    written before the account existed -- migration 20260724000000 line 26)
    that carry that Discord id as user_id -- leaving cost_usd untouched so
    the audit record's historical cost/latency aggregates stay intact (the
    monthly budget is unaffected either way: it sums budget_ledger, which
    has no person_id); deletes tool-call telemetry; the
    person row goes last so identities cascade. Idempotent -- a second call
    deletes nothing. Traces from OTHER Discord accounts this person may have
    used, but never linked, are out of reach -- there is no stored
    association to find them by."""
    pid = uuid.UUID(person_id)
    async with pool.acquire() as conn:
        async with conn.transaction():
            discord_rows = await conn.fetch(
                "select external_id from identities where provider = 'discord'"
                " and person_id = $1",
                pid,
            )
            discord_ids = [row["external_id"] for row in discord_rows]
            await conn.execute(
                "update run_traces set person_id = null, user_id = null,"
                " guild_id = null, question = '[deleted]' where person_id = $1",
                pid,
            )
            await conn.execute(
                "update run_traces set person_id = null, user_id = null,"
                " guild_id = null, question = '[deleted]' where person_id is null"
                " and user_id = any($1::text[])",
                discord_ids,
            )
            await conn.execute("delete from mcp_tool_calls where person_id = $1", pid)
            status = await conn.execute("delete from persons where person_id = $1", pid)
            return status == "DELETE 1"
