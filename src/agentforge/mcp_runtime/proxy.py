"""MCP stdio process exposing the trusted parent's exact tool subset."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import suppress

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from agentforge.mcp_runtime.bridge import BRIDGE_KEY, BRIDGE_PORT


async def run(resource: str, port: int, key: str) -> None:
    server = Server("agentforge-scoped-resource")

    async def request(method: str, **kwargs) -> dict:
        async with asyncio.timeout(310):
            reader, writer = await asyncio.open_connection("127.0.0.1", port, limit=2 * 1024 * 1024)
            try:
                frame = json.dumps({"resource": resource, "key": key, "method": method, **kwargs})
                writer.write(frame.encode("utf-8") + b"\n")
                await writer.drain()
                return json.loads(await reader.readline())
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        response = await request("list")
        return [types.Tool.model_validate(tool) for tool in response["tools"]]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> types.CallToolResult:
        result = await request("call", tool=name, arguments=arguments)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
            structuredContent=result,
            isError=result.get("ok") is False,
        )

    async with stdio_server() as (stdin, stdout):
        await server.run(stdin, stdout, server.create_initialization_options())


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Expected a resource ID")
    try:
        asyncio.run(run(sys.argv[1], int(os.environ[BRIDGE_PORT]), os.environ[BRIDGE_KEY]))
    except (KeyError, ValueError, OSError):
        raise SystemExit("AgentForge MCP broker is unavailable") from None


if __name__ == "__main__":
    main()
