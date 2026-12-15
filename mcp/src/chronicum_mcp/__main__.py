from __future__ import annotations

import argparse
import sys

import uvicorn

from chronicum_mcp.config import api_token, api_url, is_default_or_open_token
from chronicum_mcp.http_auth import BearerAuthMiddleware
from chronicum_mcp.tools import create_mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Chronicum MCP server")
    parser.add_argument("--http", action="store_true", help="Serve Streamable HTTP instead of stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--path", default="/mcp", help="HTTP MCP path (default /mcp)")
    args = parser.parse_args(argv)

    mcp = create_mcp()
    if not args.http:
        mcp.run(transport="stdio")
        return

    token = api_token()
    if is_default_or_open_token(token):
        # Never serve MCP without a real token, even on localhost: any local process could call it.
        parser.error("HTTP mode needs CHRONICUM_TOKEN or WEB_API_TOKEN set to a real secret")
    # mcp 2.x: the endpoint path is passed to streamable_http_app().
    app = mcp.streamable_http_app(streamable_http_path=args.path)

    if hasattr(app, "add_middleware"):
        app.add_middleware(BearerAuthMiddleware, token=token, allow_placeholder_secrets=False)
        asgi = app
    else:
        asgi = BearerAuthMiddleware(app, token, allow_placeholder_secrets=False)

    print(f"Chronicum MCP HTTP http://{args.host}:{args.port}{args.path} → API {api_url()}", file=sys.stderr)
    uvicorn.run(asgi, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
