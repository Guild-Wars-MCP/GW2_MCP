"""Trusted in-process identity: person_id flows to tools as MCP request
metadata, honored only by servers built with trust_caller_identity=True
(spec: identity resolution).

A contextvars.ContextVar design was tried first
(test_spike_contextvar_crosses_inmemory_transport, now deleted per the
task brief) and disproved empirically: fastmcp's Client.__aenter__ spawns
the server's session task via asyncio.create_task, which copies the
caller's context at task-creation time -- before any later per-call
.set() -- so the tool handler always observed None. Request metadata does
not have that problem: it travels as part of each tools/call JSON-RPC
message and is exposed to the handler per-call via fastmcp's own
request-scoped Context (verified against fastmcp 3.4.4:
context.request_context.meta)."""

from __future__ import annotations

import asyncio
import json

from fastmcp import Client, FastMCP
from fastmcp.server.dependencies import get_context

import gw2mcp.mcpserver.app as app_module
from gw2mcp.agent.mcp_client import AgentMcpClient, build_client_factory
from gw2mcp.agent.toolcall import AgentToolExecutor
from gw2mcp.agent.types import RunTrace, ToolCall, UserContext
from gw2mcp.mcpserver.app import create_server
from gw2mcp.mcpserver.person_context import TRUSTED_PERSON_META_KEY, person_id_from_meta


def _probe_server(*, trust_caller_identity: bool) -> FastMCP:
    """A lightweight FastMCP server (no DB deps) mirroring what
    create_server(trust_caller_identity=...) wires: the trust flag stored on
    the instance, consumed by a tool via the verified meta accessor
    (context.request_context.meta, reached here through get_context() --
    the same accessor a Context-annotated tool parameter would give)."""
    mcp = FastMCP("probe")
    mcp._gw2mcp_trust_caller_identity = trust_caller_identity

    @mcp.tool
    async def whoami() -> dict:
        ctx = get_context()
        meta = ctx.request_context.meta if ctx.request_context else None
        trusted = getattr(ctx.fastmcp, "_gw2mcp_trust_caller_identity", False)
        return {"person_id": person_id_from_meta(meta, trusted=trusted)}

    return mcp


async def test_meta_crosses_inmemory_transport():
    """DECISION TEST (spec: identity resolution). Confirms the chosen
    mechanism -- MCP request metadata, not a contextvar -- reaches the tool
    handler through fastmcp's in-memory transport, and that a trusted server
    with no incoming meta still fails closed to None (no meta sent is not
    treated as "trust anything")."""
    mcp = _probe_server(trust_caller_identity=True)
    async with Client(mcp) as client:
        result = await client.call_tool("whoami", {}, meta={TRUSTED_PERSON_META_KEY: "person-42"})
        assert result.data["person_id"] == "person-42"

        no_meta_result = await client.call_tool("whoami", {})
        assert no_meta_result.data["person_id"] is None


async def test_untrusted_server_ignores_meta():
    """Spoof-proof property: a server not built with trust_caller_identity=True
    ignores the same meta key even though the caller sent it."""
    mcp = _probe_server(trust_caller_identity=False)
    async with Client(mcp) as client:
        result = await client.call_tool("whoami", {}, meta={TRUSTED_PERSON_META_KEY: "person-42"})
    assert result.data["person_id"] is None


def test_create_server_default_is_untrusted(server_deps):
    """Pins the REAL create_server (not the hand-rolled _probe_server duplicate
    above): its default must stay untrusted, or HTTP/stdio servers would
    silently start honoring caller-supplied identity."""
    assert create_server(server_deps)._gw2mcp_trust_caller_identity is False


def test_create_server_trust_caller_identity_true(server_deps):
    """Pins the REAL create_server's opt-in path."""
    server = create_server(server_deps, trust_caller_identity=True)
    assert server._gw2mcp_trust_caller_identity is True


def test_build_client_factory_in_memory_branch_is_trusted(monkeypatch, settings):
    """Pins the REAL production constructor call inside build_client_factory
    -- not a duplicate. Deleting trust_caller_identity=True from
    build_client_factory (or moving it to the wrong branch) must fail this
    test: create_server is a local import inside build_client_factory
    (`from gw2mcp.mcpserver.app import create_server`), so patching the
    attribute on gw2mcp.mcpserver.app before calling build_client_factory
    intercepts that import and records what it was actually called with,
    then delegates to the real implementation."""
    recorded_kwargs: dict = {}
    real_create_server = app_module.create_server

    def spy_create_server(*args, **kwargs):
        recorded_kwargs.update(kwargs)
        return real_create_server(*args, **kwargs)

    monkeypatch.setattr(app_module, "create_server", spy_create_server)

    build_client_factory(settings)

    assert recorded_kwargs.get("trust_caller_identity") is True


def test_person_id_from_meta_shapes():
    assert person_id_from_meta(None, trusted=True) is None

    class _NoKey:
        pass

    assert person_id_from_meta(_NoKey(), trusted=True) is None

    class _EmptyValue:
        gw2mcp_person_id = ""

    assert person_id_from_meta(_EmptyValue(), trusted=True) is None

    class _NonStr:
        gw2mcp_person_id = 42

    assert person_id_from_meta(_NonStr(), trusted=True) is None

    class _Good:
        gw2mcp_person_id = "person-1"

    assert person_id_from_meta(_Good(), trusted=True) == "person-1"
    assert person_id_from_meta(_Good(), trusted=False) is None


class ProbeClient:
    """Fake AgentMcpClient capturing the person_id visible inside call_tool."""

    def __init__(self, delay_s: float = 0.0, raise_exc: bool = False) -> None:
        self.seen: list[str | None] = []
        self._delay_s = delay_s
        self._raise = raise_exc

    async def call_tool(self, name: str, arguments: dict, person_id: str | None = None) -> str:
        await asyncio.sleep(self._delay_s)
        self.seen.append(person_id)
        if self._raise:
            raise RuntimeError("boom")
        return "{}"


def _executor(client, person_id: str | None) -> AgentToolExecutor:
    return AgentToolExecutor(
        client, RunTrace(question="q", model_id="m"), UserContext(person_id=person_id)
    )


async def test_executor_passes_person():
    client = ProbeClient()
    await _executor(client, "person-1").execute(ToolCall(id="1", name="t", arguments={}))
    assert client.seen == ["person-1"]


async def test_executor_passes_none_without_person():
    client = ProbeClient()
    await _executor(client, None).execute(ToolCall(id="1", name="t", arguments={}))
    assert client.seen == [None]


async def test_parallel_executors_are_isolated():
    a, b = ProbeClient(delay_s=0.01), ProbeClient(delay_s=0.01)
    await asyncio.gather(
        _executor(a, "person-a").execute(ToolCall(id="1", name="t", arguments={})),
        _executor(b, "person-b").execute(ToolCall(id="2", name="t", arguments={})),
    )
    assert a.seen == ["person-a"] and b.seen == ["person-b"]


async def test_executor_error_conversion_still_works():
    client = ProbeClient(raise_exc=True)
    result = await _executor(client, "person-1").execute(ToolCall(id="1", name="t", arguments={}))
    assert result.is_error
    assert client.seen == ["person-1"]


async def test_end_to_end_executor_through_real_mcp_client():
    """Proves the whole chain end to end: executor -> AgentMcpClient ->
    fastmcp request meta -> tool, over the real in-memory transport (not the
    fake ProbeClient used above)."""
    mcp = _probe_server(trust_caller_identity=True)
    async with AgentMcpClient.from_inmemory(mcp) as client:
        executor = AgentToolExecutor(
            client, RunTrace(question="q", model_id="m"), UserContext(person_id="person-7")
        )
        result = await executor.execute(ToolCall(id="1", name="whoami", arguments={}))
    assert not result.is_error
    assert json.loads(result.content)["person_id"] == "person-7"
