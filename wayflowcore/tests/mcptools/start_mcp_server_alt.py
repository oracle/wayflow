# Copyright © 2026 Oracle and/or its affiliates.
#
# This software is under the Apache License 2.0
# (LICENSE-APACHE or http://www.apache.org/licenses/LICENSE-2.0) or Universal Permissive License
# (UPL) 1.0 (LICENSE-UPL or https://oss.oracle.com/licenses/upl), at your option.

import argparse
import json
from collections.abc import AsyncGenerator
from typing import Literal

import uvicorn
from fastmcp import Context as FastMCPContext
from fastmcp import FastMCP
from mcp.server import MCPServer
from mcp.types.version import LATEST_PROTOCOL_VERSION
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from wayflowcore.mcp.mcphelpers import mcp_streaming_tool


def create_server(implementation: Literal["fastmcp", "official"]) -> FastMCP | MCPServer:
    """Alternate MCP server exposing a different tool set.

    This server is used to validate that WayFlow's MCP session persistence does
    not cause two different toolboxes (backed by different transports/servers) to
    collide and return the same tool list.
    """

    server_class = FastMCP if implementation == "fastmcp" else MCPServer
    server = server_class(
        name="Alternate MCP Server",
        instructions="Alternate MCP Server with a different tool set.",
    )

    @server.tool(description="Return the result of the alt_add operation between numbers a and b")
    def alt_add_tool(a: int, b: int) -> int:
        return a + b

    @server.tool(description="Return the result of the alt_mul operation between numbers a and b")
    def alt_mul_tool(a: int, b: int) -> int:
        return a * b

    async def alt_stream_tool() -> AsyncGenerator[str, None]:
        yield "first chunk"
        yield "second chunk"
        yield "final result"

    context_cls = FastMCPContext if implementation == "fastmcp" else None
    server.tool(description="Stream two chunks and return a final result")(
        mcp_streaming_tool(alt_stream_tool, context_cls=context_cls)
    )

    return server


def restrict_protocol(app: ASGIApp, protocol_version: str) -> ASGIApp:
    """Simulate a deployment that accepts only one protocol revision."""

    async def restricted(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != "/mcp":
            await app(scope, receive, send)
            return

        request = Request(scope, receive)
        version = request.headers.get("mcp-protocol-version")
        if version is not None and version != protocol_version:
            await Response(status_code=400)(scope, receive, send)
            return
        if protocol_version == LATEST_PROTOCOL_VERSION or request.method != "POST":
            if version is None and protocol_version == LATEST_PROTOCOL_VERSION:
                await Response(status_code=400)(scope, receive, send)
            else:
                await app(scope, receive, send)
            return

        # A handshake-era server may select an earlier revision than the
        # client proposed. Have the real SDK server initialize at that revision.
        body = await request.body()
        message = json.loads(body)
        if message.get("method") == "initialize":
            message["params"]["protocolVersion"] = protocol_version
            body = json.dumps(message).encode()
        sent_body = False

        async def receive_request() -> dict:
            nonlocal sent_body
            if sent_body:
                return await receive()
            sent_body = True
            return {"type": "http.request", "body": body}

        await app(scope, receive_request, send)

    return restricted


def main(
    host: str,
    port: int,
    mode: Literal["sse", "streamable-http", "stdio"],
    ssl_keyfile: str | None,
    ssl_certfile: str | None,
    ssl_ca_certs: str | None,
    ssl_cert_reqs: int,
    implementation: Literal["fastmcp", "official"],
    protocol_version: str | None,
) -> None:
    server = create_server(implementation)
    if mode == "stdio":
        server.run(transport="stdio")
        return
    if isinstance(server, FastMCP):
        app = server.http_app(transport=mode)
    elif mode == "sse":
        app = server.sse_app(host=host)
    else:
        app = server.streamable_http_app(host=host)
    asgi_app = restrict_protocol(app, protocol_version) if protocol_version else app
    uvicorn.run(
        asgi_app,
        host=host,
        port=port,
        ssl_keyfile=ssl_keyfile,
        ssl_certfile=ssl_certfile,
        ssl_ca_certs=ssl_ca_certs,
        ssl_cert_reqs=ssl_cert_reqs,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Start alternate MCP test server.")

    parser.add_argument("--host", type=str)
    parser.add_argument("--port", type=int)
    parser.add_argument("--mode", choices=["sse", "streamable-http", "stdio"], required=True)
    parser.add_argument("--ssl_keyfile", type=str)
    parser.add_argument("--ssl_certfile", type=str)
    parser.add_argument("--ssl_ca_certs", type=str)
    parser.add_argument("--ssl_cert_reqs", type=int)
    parser.add_argument("--implementation", choices=["fastmcp", "official"], default="fastmcp")
    parser.add_argument("--protocol-version")

    args = parser.parse_args()
    main(
        host=args.host,
        port=args.port,
        mode=args.mode,
        ssl_keyfile=args.ssl_keyfile,
        ssl_certfile=args.ssl_certfile,
        ssl_ca_certs=args.ssl_ca_certs,
        ssl_cert_reqs=args.ssl_cert_reqs,
        implementation=args.implementation,
        protocol_version=args.protocol_version,
    )
