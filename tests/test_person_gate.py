"""MCP person gate: pass-through without token; per-person limit; fail-closed."""

from __future__ import annotations

import contextlib
import uuid

import pytest
from fastmcp.exceptions import ToolError

from gw2mcp.mcpserver import person_gate
from gw2mcp.mcpserver.person_gate import PersonGateMiddleware, admit


class FakeToken:
    claims = {"sub": "user_01ABC"}


class FakeConn:
    """One ordered call log shared by persons.py's direct pool.fetchrow/execute
    calls AND admit()'s acquire()'d connection (test_gating.py's shape), so
    full-flow tests can assert relative ordering and full silence alike."""

    def __init__(
        self,
        count=0,
        raises=False,
        fail_insert=False,
        person_row=None,
        existing_person=True,
    ):
        self._count = count
        self._raises = raises
        self._fail_insert = fail_insert
        self._person_row = person_row or {
            "person_id": "00000000-0000-0000-0000-000000000001",
            "tier": "linked",
        }
        self._existing_person = existing_person
        self.calls: list[tuple[str, tuple]] = []

    async def fetchrow(self, query, *args):
        self.calls.append((query, args))
        if self._raises:
            raise ConnectionError("db down")
        if "insert into persons" in query:
            return self._person_row
        if "from persons where workos_user_id" in query:
            return self._person_row if self._existing_person else None
        return {"n": self._count}

    async def execute(self, query, *args):
        self.calls.append((query, args))
        if self._raises:
            raise ConnectionError("db down")
        if self._fail_insert and "insert into mcp_tool_calls" in query:
            raise ConnectionError("insert boom")
        return "INSERT 0 1"

    def transaction(self):
        @contextlib.asynccontextmanager
        async def tx():
            yield

        return tx()


class FakePool(FakeConn):
    """persons.py calls pool.fetchrow/execute directly (no acquire()); admit()
    goes through pool.acquire(). Both funnel into this same call log, matching
    test_persons.py's FakePool(FakeConn) shape."""

    def acquire(self):
        @contextlib.asynccontextmanager
        async def acq():
            yield self

        return acq()


class FakeDeps:
    def __init__(self, pool):
        from gw2mcp.common.settings import Settings

        self.pool = pool
        self.settings = Settings(_env_file=None)


class FakeHolder:
    def __init__(self, pool):
        self._deps = FakeDeps(pool)

    async def get(self):
        return self._deps


class FakeContext:
    class message:
        name = "wiki_search"


async def _call_next(context):
    return "TOOL_RESULT"


async def test_no_token_passes_through(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: None)
    mw = PersonGateMiddleware(FakeHolder(FakePool()))
    assert await mw.on_call_tool(FakeContext(), _call_next) == "TOOL_RESULT"


async def test_under_limit_allows_and_records(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())
    pool = FakePool(count=0)
    mw = PersonGateMiddleware(FakeHolder(pool))
    assert await mw.on_call_tool(FakeContext(), _call_next) == "TOOL_RESULT"
    assert any("insert into mcp_tool_calls" in q for q, _ in pool.calls)


async def test_over_limit_denies(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())
    pool = FakePool(count=10_000)
    mw = PersonGateMiddleware(FakeHolder(pool))
    with pytest.raises(ToolError):
        await mw.on_call_tool(FakeContext(), _call_next)


async def test_db_error_fails_closed(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())
    mw = PersonGateMiddleware(FakeHolder(FakePool(raises=True)))
    with pytest.raises(ToolError):
        await mw.on_call_tool(FakeContext(), _call_next)


async def test_no_pool_fails_closed(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())
    mw = PersonGateMiddleware(FakeHolder(None))
    with pytest.raises(ToolError):
        await mw.on_call_tool(FakeContext(), _call_next)


async def test_holder_failure_fails_closed(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())

    class ExplodingHolder:
        async def get(self):
            raise ConnectionError("connection to server at 127.0.0.1:54322 refused")

    mw = PersonGateMiddleware(ExplodingHolder())
    with pytest.raises(ToolError) as excinfo:
        await mw.on_call_tool(FakeContext(), _call_next)
    assert "127.0.0.1" not in str(excinfo.value)  # no internal details leak


async def test_count_and_insert_share_one_locked_transaction(settings):
    # admit() called directly, bypassing person resolution entirely: lock,
    # count, insert land on ONE conn, in that order.
    pool = FakePool(count=0)
    pid = uuid.uuid4()
    await admit(pool, pid, "some_tool", settings)
    calls = pool.calls
    assert calls[0][0].startswith("select pg_advisory_xact_lock")
    assert "select count(*)" in calls[1][0]
    assert "insert into mcp_tool_calls" in calls[2][0]


async def test_oversized_tool_name_rejected_before_db_write(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())
    pool = FakePool()
    mw = PersonGateMiddleware(FakeHolder(pool))

    class OversizedContext:
        class message:
            name = "x" * 200

    with pytest.raises(ToolError):
        await mw.on_call_tool(OversizedContext(), _call_next)
    assert pool.calls == []  # rejected before any statement — DB never touched


async def test_no_inline_prune_on_request_path(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())
    pool = FakePool(count=0)
    mw = PersonGateMiddleware(FakeHolder(pool))
    await mw.on_call_tool(FakeContext(), _call_next)
    assert not any("delete from mcp_tool_calls" in q for q, _ in pool.calls)


async def test_existing_person_resolved_without_upsert(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())
    pool = FakePool(count=0, existing_person=True)
    mw = PersonGateMiddleware(FakeHolder(pool))
    await mw.on_call_tool(FakeContext(), _call_next)
    assert not any("insert into persons" in q for q, _ in pool.calls)


async def test_new_person_falls_back_to_get_or_create(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())
    pool = FakePool(count=0, existing_person=False)
    mw = PersonGateMiddleware(FakeHolder(pool))
    await mw.on_call_tool(FakeContext(), _call_next)
    assert any("insert into persons" in q for q, _ in pool.calls)


async def test_insert_failure_fails_closed(monkeypatch):
    monkeypatch.setattr(person_gate, "get_access_token", lambda: FakeToken())
    pool = FakePool(count=0, fail_insert=True)
    mw = PersonGateMiddleware(FakeHolder(pool))
    with pytest.raises(ToolError):
        await mw.on_call_tool(FakeContext(), _call_next)
