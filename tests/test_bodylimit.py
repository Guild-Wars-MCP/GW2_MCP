"""Tests for BodyLimitMiddleware (credible-challenge C7).

Two layers:
  - pure-ASGI unit tests against fake downstream apps (no FastMCP/Starlette
    involved) — fast, and able to simulate edge cases like a downstream that
    starts its own response before finishing reading the body;
  - real end-to-end tests against `create_server(...).http_app(middleware=
    [...])` with the ASGI lifespan actually running, proving the fix against
    FastMCP's real streamable-HTTP POST handler — the one that swallows a
    raised exception in a blanket `except Exception` and turns it into its
    own 500, which is exactly what degraded oversized chunked requests to a
    500 instead of a 413 before this fix.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import httpx
from httpx import ASGITransport
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from gw2mcp.mcpserver.app import create_server
from gw2mcp.mcpserver.bodylimit import BodyLimitMiddleware

MAX = 100


def _http_scope(headers: list[tuple[bytes, bytes]]) -> dict:
    return {"type": "http", "method": "POST", "path": "/x", "headers": headers}


class RecordingApp:
    """Downstream ASGI app: records whether it was invoked at all, and
    drains receive() until the body is complete (or an exception — e.g.
    the middleware's _TooLarge — unwinds the call)."""

    def __init__(self) -> None:
        self.called = False
        self.received_bodies: list[bytes] = []

    async def __call__(self, scope, receive, send) -> None:
        self.called = True
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            self.received_bodies.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _chunked_receive(chunks: list[bytes]):
    """A receive() that yields one http.request message per chunk, each
    flagged more_body=True except the last."""
    remaining = list(chunks)

    async def receive():
        body = remaining.pop(0)
        return {"type": "http.request", "body": body, "more_body": bool(remaining)}

    return receive


class Recorder:
    """A send() that records every message so tests can inspect the
    response status/body without a real ASGI server."""

    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def __call__(self, message: dict) -> None:
        self.messages.append(message)

    @property
    def status(self) -> int | None:
        for m in self.messages:
            if m["type"] == "http.response.start":
                return m["status"]
        return None

    @property
    def body(self) -> bytes:
        return b"".join(
            m.get("body", b"")
            for m in self.messages
            if m["type"] == "http.response.body"
        )


async def test_declared_content_length_over_cap_rejected_without_reading_body():
    app = RecordingApp()
    mw = BodyLimitMiddleware(app, MAX)
    scope = _http_scope([(b"content-length", b"999999")])
    send = Recorder()

    async def receive():
        raise AssertionError("body must not be read once content-length exceeds cap")

    await mw(scope, receive, send)

    assert send.status == 413
    assert app.called is False


async def test_malformed_content_length_rejected_without_reading_body():
    app = RecordingApp()
    mw = BodyLimitMiddleware(app, MAX)
    scope = _http_scope([(b"content-length", b"not-a-number")])
    send = Recorder()

    async def receive():
        raise AssertionError("body must not be read on a malformed content-length")

    await mw(scope, receive, send)

    assert send.status == 413
    assert app.called is False


async def test_streamed_body_crossing_cap_mid_stream_rejected():
    app = RecordingApp()
    mw = BodyLimitMiddleware(app, MAX)
    scope = _http_scope([])  # no content-length: chunked/streamed body
    receive = _chunked_receive([b"a" * 60, b"b" * 60])  # 120 total > MAX
    send = Recorder()

    await mw(scope, receive, send)

    assert send.status == 413


async def test_under_cap_request_passes_through():
    app = RecordingApp()
    mw = BodyLimitMiddleware(app, MAX)
    scope = _http_scope([(b"content-length", b"10")])
    receive = _chunked_receive([b"0123456789"])
    send = Recorder()

    await mw(scope, receive, send)

    assert app.called is True
    assert app.received_bodies == [b"0123456789"]
    assert send.status == 200
    assert send.body == b"ok"


async def test_non_http_scopes_pass_through_untouched():
    seen_types: list[str] = []

    async def app(scope, receive, send):
        seen_types.append(scope["type"])

    mw = BodyLimitMiddleware(app, MAX)

    async def receive():
        return {"type": "lifespan.startup"}

    for scope_type in ("lifespan", "websocket"):
        send = Recorder()
        await mw({"type": scope_type}, receive, send)

    assert seen_types == ["lifespan", "websocket"]


class StartsResponseBeforeReadingBody:
    """Simulates a route that begins streaming its own response before it
    has finished reading the request body — the one case where a fresh 413
    can no longer be injected once the cap is crossed (M4)."""

    async def __call__(self, scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        while True:
            message = await receive()
            if message["type"] != "http.request" or not message.get("more_body", False):
                break
        # Only reached if the cap was never crossed.
        await send({"type": "http.response.body", "body": b"complete", "more_body": False})


async def test_response_already_started_when_cap_crossed_does_not_crash():
    """Once headers are already on the wire, BodyLimitMiddleware can't
    inject a fresh 413 — it aborts the wrapped app instead, and must not let
    that exception escape and tear down the whole connection."""
    app = StartsResponseBeforeReadingBody()
    mw = BodyLimitMiddleware(app, MAX)
    scope = _http_scope([])
    receive = _chunked_receive([b"a" * 60, b"b" * 60])  # 120 > MAX(100)
    send = Recorder()

    await mw(scope, receive, send)  # must not raise

    # Only the app's own pre-overflow 200 start reached the wire; its body
    # send (after the read loop) was never reached because the abort
    # happened first, and nothing else was injected over the sent headers.
    assert send.status == 200
    assert send.body == b""


async def test_taskgroup_wrapped_too_large_does_not_crash():
    """Reproduces the reviewer's synthetic-route finding: a downstream that
    reads the body inside a TaskGroup gets `_TooLarge` back wrapped in a
    BaseExceptionGroup, even for a single child task. The middleware must
    unwrap and absorb a pure-_TooLarge group rather than letting an
    unhandled ExceptionGroup crash the connection."""

    class TaskGroupApp:
        async def __call__(self, scope, receive, send) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})

            async def read_all() -> None:
                while True:
                    message = await receive()
                    if (
                        message["type"] != "http.request"
                        or not message.get("more_body", False)
                    ):
                        break

            async with asyncio.TaskGroup() as tg:
                tg.create_task(read_all())

    app = TaskGroupApp()
    mw = BodyLimitMiddleware(app, MAX)
    scope = _http_scope([])
    receive = _chunked_receive([b"a" * 60, b"b" * 60])  # 120 > MAX(100)
    send = Recorder()

    await mw(scope, receive, send)  # must not raise

    assert send.status == 200


# --- Real end-to-end tests: FastMCP's actual streamable-HTTP app --------
#
# httpx.ASGITransport does not run the ASGI lifespan protocol on its own, so
# the app's lifespan is driven explicitly — otherwise FastMCP's streamable-
# HTTP session manager never gets constructed and /mcp requests fail before
# ever reaching BodyLimitMiddleware's logic.

E2E_MAX = 1024


async def _achunks(chunks: list[bytes]):
    for c in chunks:
        yield c


@asynccontextmanager
async def _e2e_client(server_deps):
    """A real FastMCP HTTP app with BodyLimitMiddleware wired in exactly as
    __main__.py does (via the `middleware=` hook on http_app()), plus a
    minimal custom route that reads the body directly — proving the fix
    protects both the built-in /mcp endpoint and ordinary custom routes.

    This is a plain async context manager invoked directly inside each test
    (not a pytest fixture): anyio's task-group-backed lifespan cancel scope
    must be entered and exited in the same asyncio task, and pytest-asyncio
    does not guarantee that for an async-generator fixture's setup vs.
    teardown phase — entering/exiting inline in the test body keeps it all
    in one task."""
    server_deps.settings.http_max_body_bytes = E2E_MAX
    mcp = create_server(server_deps)

    @mcp.custom_route("/echo-body", methods=["POST"])
    async def echo_body(request: Request) -> PlainTextResponse:
        body = await request.body()
        return PlainTextResponse(f"got {len(body)} bytes")

    app = mcp.http_app(middleware=[Middleware(BodyLimitMiddleware, max_bytes=E2E_MAX)])
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


async def test_e2e_chunked_over_cap_rejected_on_mcp_endpoint(server_deps):
    """The regression this fix targets: a chunked (no content-length) body
    that crosses the cap while FastMCP's own POST handler is reading it
    (mcp/server/streamable_http.py's `_handle_post_request`, which wraps the
    read in a blanket `except Exception`) must still surface to the client
    as a 413, not degrade into that handler's own 500."""
    async with _e2e_client(server_deps) as client:
        big = b"x" * (E2E_MAX + 500)
        resp = await client.post(
            "/mcp",
            content=_achunks([big[:600], big[600:]]),
            headers={
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
            },
        )
        assert resp.status_code == 413


async def test_e2e_chunked_over_cap_rejected_on_custom_route(server_deps):
    async with _e2e_client(server_deps) as client:
        big = b"x" * (E2E_MAX + 500)
        resp = await client.post("/echo-body", content=_achunks([big[:600], big[600:]]))
        assert resp.status_code == 413


async def test_e2e_under_cap_chunked_passes_through_with_body_intact(server_deps):
    async with _e2e_client(server_deps) as client:
        small = b"y" * 100
        resp = await client.post("/echo-body", content=_achunks([small[:40], small[40:]]))
        assert resp.status_code == 200
        assert resp.text == f"got {len(small)} bytes"


async def test_e2e_declared_content_length_over_cap_rejected(server_deps):
    async with _e2e_client(server_deps) as client:
        resp = await client.post("/echo-body", content=b"z" * (E2E_MAX + 1))
        assert resp.status_code == 413
