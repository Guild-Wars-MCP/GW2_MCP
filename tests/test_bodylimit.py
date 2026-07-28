"""Pure-ASGI unit tests for BodyLimitMiddleware (credible-challenge C7):
oversized requests are rejected with a 413 before the wrapped app ever
touches the body, under-cap requests pass through untouched, and non-http
scopes (lifespan/websocket) are never intercepted."""

from __future__ import annotations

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
