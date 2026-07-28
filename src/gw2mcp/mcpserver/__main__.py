"""CLI entrypoint: run the gw2mcp tool server over stdio (default) or HTTP."""

from __future__ import annotations

import argparse

from starlette.middleware import Middleware

from gw2mcp.common.logging import setup_logging
from gw2mcp.common.settings import get_settings
from gw2mcp.mcpserver.app import create_server
from gw2mcp.mcpserver.bodylimit import BodyLimitMiddleware


def main() -> None:
    parser = argparse.ArgumentParser(description="GW2 wiki/API MCP tool server")
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    setup_logging()
    server = create_server()
    if args.transport == "http":
        settings = get_settings()
        port = args.port or settings.mcp_http_port
        # FastMCP's http_app()/run_http_async() accept a `middleware=` list of
        # plain Starlette-style ASGI middleware — the supported extension
        # point for this (verified against fastmcp 3.4.4's TransportMixin) —
        # so BodyLimitMiddleware is threaded through server.run() rather than
        # hand-wrapping the ASGI app ourselves, which would mean
        # re-implementing run_http_async's uvicorn config, banner, and
        # lifespan handling. See bodylimit.py for the middleware itself.
        server.run(
            transport="http",
            host="127.0.0.1",
            port=port,
            middleware=[
                Middleware(BodyLimitMiddleware, max_bytes=settings.http_max_body_bytes)
            ],
        )
    else:
        server.run()


if __name__ == "__main__":
    main()
