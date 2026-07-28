"""ASGI body-size cap (credible-challenge C7): reject oversized requests
before FastMCP buffers/parses them.

Pure ASGI middleware — no FastMCP/Starlette imports beyond typing — so it
plugs directly into FastMCP's supported `middleware=` hook (a list of
`starlette.middleware.Middleware` entries accepted by `FastMCP.http_app()`
and threaded through `FastMCP.run(transport="http", ...)`); it does not need
to hand-wrap the app returned by `http_app()`.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send


class _TooLarge(Exception):
    """Internal signal: a streamed body crossed the cap mid-request."""


class BodyLimitMiddleware:
    """Rejects any HTTP request whose body exceeds ``max_bytes`` with a 413.

    Two checks, both before the wrapped app sees a byte of body:
      - a declared ``Content-Length`` over the cap (or one that fails to
        parse as an int) is rejected without ever calling ``receive()``;
      - for chunked/streamed bodies (no ``Content-Length``, or one that
        understates the true size), the running total is tracked as the
        wrapped app calls ``receive()``, and the request is aborted the
        instant it crosses the cap.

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

        async def limited_receive() -> Message:
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > self._max:
                    raise _TooLarge()
            return message

        try:
            await self._app(scope, limited_receive, send)
        except _TooLarge:
            await self._reject(send)

    async def _reject(self, send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"request body too large"})
