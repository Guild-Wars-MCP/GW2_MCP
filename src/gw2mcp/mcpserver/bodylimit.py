"""ASGI body-size cap (credible-challenge C7): reject oversized requests
before FastMCP buffers/parses them.

Pure ASGI middleware — no FastMCP/Starlette imports beyond typing — so it
plugs directly into FastMCP's supported `middleware=` hook (a list of
`starlette.middleware.Middleware` entries accepted by `FastMCP.http_app()`
and threaded through `FastMCP.run(transport="http", ...)`); it does not need
to hand-wrap the app returned by `http_app()`.

Why the streamed-body path doesn't just raise and rely on the exception
propagating out: the MCP SDK's own POST handler
(`mcp/server/streamable_http.py::_handle_post_request`) wraps its entire
body-read-and-dispatch in a blanket `except Exception`, so an exception
raised from inside `receive()` — called deep inside
`starlette.requests.Request.body()` — never reaches this middleware's own
try/except at all: it's caught internally and turned into MCP's own 500
JSON-RPC error, sent via the very `send` this middleware handed it. Relying
on the exception to propagate would silently degrade an oversized chunked
request from a 413 into a 500.

Instead, `limited_receive` reacts to an overflow synchronously: the instant
it detects the cap has been crossed it sends the 413 itself (via the raw,
un-wrapped `send`), then hands the wrapped app a normal-looking end-of-body
message so it unwinds on its own (parses whatever was read so far, fails its
own validation, tries to respond) instead of hanging or raising into code
that isn't expecting it. `limited_send` then drops anything the wrapped app
still tries to send afterwards — including its own attempted error
response — so the client only ever sees our 413.

The exception path (`_TooLarge`, including one bundled into a
`BaseExceptionGroup` by a downstream `TaskGroup` — observed with a Starlette
route that starts streaming its own response before it finishes reading the
request body) is kept as a fallback for that one case where a response has
already started: a fresh 413 can no longer be injected over already-sent
headers, so `limited_receive` raises instead, and the exception-group
handling below stops that from tearing down the whole connection.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send


class _TooLarge(Exception):
    """Internal signal: a streamed body crossed the cap after the wrapped
    app had already started its own response, so a fresh 413 can no longer
    be injected — the wrapped app is aborted instead."""


class BodyLimitMiddleware:
    """Rejects any HTTP request whose body exceeds ``max_bytes`` with a 413.

    Two checks, both completing before the wrapped app sees a byte of body:
      - a declared ``Content-Length`` over the cap (or one that fails to
        parse as an int) is rejected without ever calling ``receive()``;
      - for chunked/streamed bodies (no ``Content-Length``, or one that
        understates the true size), the running total is tracked as the
        wrapped app calls ``receive()``, and the 413 is sent the instant it
        crosses the cap — synchronously, not via a raised exception, so it
        still fires even when the wrapped app swallows exceptions from its
        own body-reading code (as the MCP SDK's POST handler does).

    Non-HTTP scopes (``lifespan``, ``websocket``) pass straight through.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self._app = app
        self._max = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length")
        if declared is not None:
            try:
                if int(declared) > self._max:
                    await self._reject(send)
                    return
            except ValueError:
                await self._reject(send)
                return

        seen = 0
        response_started = False
        rejected = False

        async def limited_send(message: Message) -> None:
            nonlocal response_started
            if rejected:
                # Either we already completed our own 413, or the wrapped
                # app's response had already started when the cap was
                # crossed and we gave up trying to inject one — either way,
                # nothing else the wrapped app sends should reach the wire.
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        async def limited_receive() -> Message:
            nonlocal seen, rejected
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > self._max:
                    if response_started:
                        # Headers are already on the wire; a fresh 413 can't
                        # be injected over them. Abort the wrapped app —
                        # the exception-group handling below keeps this
                        # from crashing the whole connection.
                        rejected = True
                        raise _TooLarge()
                    rejected = True
                    await self._reject(send)
                    # Let the wrapped app unwind normally instead of hanging
                    # on more chunks that will never come, or raising into
                    # code that doesn't expect it. Whatever it does next
                    # (parse a truncated body, fail, try to respond) is
                    # silently dropped by limited_send above.
                    return {"type": "http.request", "body": b"", "more_body": False}
            return message

        try:
            await self._app(scope, limited_receive, limited_send)
        except _TooLarge:
            pass
        except BaseExceptionGroup as eg:
            _mine, rest = eg.split(_TooLarge)
            if rest is not None:
                raise rest

    async def _reject(self, send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"request body too large"})
