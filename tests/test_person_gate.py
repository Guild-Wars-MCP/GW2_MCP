"""MCP person gate: pass-through without token; per-person limit; fail-closed."""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError

from gw2mcp.mcpserver import person_gate
from gw2mcp.mcpserver.person_gate import PersonGateMiddleware


class FakeToken:
    claims = {"sub": "user_01ABC"}


class FakePool:
    def __init__(self, count=0, raises=False):
        self._count = count
        self._raises = raises
        self.executed = []

    async def fetchrow(self, query, *args):
        self.executed.append((query, args))
        if self._raises:
            raise ConnectionError("db down")
        if "insert into persons" in query:
            return {"person_id": "00000000-0000-0000-0000-000000000001", "tier": "linked"}
        return {"n": self._count}

    async def execute(self, query, *args):
        self.executed.append((query, args))
        if self._raises:
            raise ConnectionError("db down")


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
    assert any("insert into mcp_tool_calls" in q for q, _ in pool.executed)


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
