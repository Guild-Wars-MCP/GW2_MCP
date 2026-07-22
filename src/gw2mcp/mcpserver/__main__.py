"""CLI entrypoint: run the gw2mcp tool server over stdio (default) or HTTP."""

from __future__ import annotations

import argparse

from gw2mcp.common.logging import setup_logging
from gw2mcp.common.settings import get_settings
from gw2mcp.mcpserver.app import create_server


def main() -> None:
    parser = argparse.ArgumentParser(description="GW2 wiki/API MCP tool server")
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    setup_logging()
    server = create_server()
    if args.transport == "http":
        port = args.port or get_settings().mcp_http_port
        server.run(transport="http", host="127.0.0.1", port=port)
    else:
        server.run()


if __name__ == "__main__":
    main()
