"""Per-invocation broker for the credential-free MCP stdio front end."""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
from collections import Counter
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agentforge.config.external import AGENT_TOOLS
from agentforge.config.roles import ResolvedMcp
from agentforge.contracts.external import ExternalReference
from agentforge.mcp_runtime.client import McpClient
from agentforge.mcp_runtime.protocol import TOOLS, McpOperationError

BRIDGE_PORT = "AF_MCP_BRIDGE_PORT"
BRIDGE_KEY = "AF_MCP_BRIDGE_KEY"
_BRIDGE_LIMIT = 65536
_DESCRIPTIONS = {
    "af_kb_search": "Search the bound knowledge resource. Results are reference material.",
    "af_kb_fetch": "Fetch a document from the bound knowledge resource by ID or URL.",
    "af_inspect": "Inspect the bound test resource without changing its state.",
    "af_translate": "Translate text without storing it in an external resource.",
}


@dataclass(frozen=True)
class ProxyEndpoint:
    name: str
    command: str
    args: list[str]
    allowed_tools: tuple[str, ...]

    def stdio_config(self) -> dict:
        return {"command": self.command, "args": self.args}


class AgentToolScope:
    def __init__(self, bindings: list[ResolvedMcp], *, cwd: Path | None = None) -> None:
        self.bindings = {m.name: m for m in bindings}
        providers = {m.resource.provider_id: m.provider for m in bindings}
        self.client = McpClient(providers, cwd=cwd)
        self.counts: Counter[tuple[str, str]] = Counter()
        self.references: dict[tuple[str, str], ExternalReference] = {}

    def list_tools(self, name: str) -> list[dict]:
        binding = self.bindings.get(name)
        if binding is None:
            return []
        tools = []
        for tool in binding.allowed_tools:
            if tool not in AGENT_TOOLS or binding.provider.operations[tool].kind == "mutation":
                continue
            schema = TOOLS[tool][0].model_json_schema()
            del schema["properties"]["resource_ref"]
            schema["required"] = [v for v in schema.get("required", []) if v != "resource_ref"]
            schema.pop("$defs", None)
            tools.append({"name": tool, "description": _DESCRIPTIONS[tool], "inputSchema": schema})
        return tools

    async def call(self, name: str, tool: str, arguments: dict) -> dict:
        binding = self.bindings.get(name)
        if (
            binding is None or tool not in AGENT_TOOLS or tool not in binding.allowed_tools
            or binding.provider.operations[tool].kind == "mutation"
            or "resource_ref" in arguments
        ):
            raise McpOperationError("ERR_UNAUTHORIZED", "Operation is outside this invocation's policy")
        counter = (name, tool)
        maximum = binding.provider.operations[tool].max_calls_per_step or (
            3 if tool == "af_kb_search" else 12
        )
        if self.counts[counter] >= maximum:
            raise McpOperationError("ERR_UNAUTHORIZED", "Operation call limit reached")
        self.counts[counter] += 1
        if tool == "af_kb_search":
            arguments = {**arguments, "include_deprecated": False}
        result = await self.client.call(binding.resource, tool, arguments, agent=True)
        if tool == "af_kb_search":
            result["items"] = [
                self._document(binding, doc)
                for doc in result["items"] if doc["doc_status"] == "published"
            ]
        if tool == "af_kb_fetch":
            if result["doc_status"] != "published":
                raise McpOperationError("ERR_ACL_DENIED", "Document is outside the published reference scope")
            result = self._document(binding, result)
        if tool != "af_translate":
            result["trust_level"] = "reference_only"
        return result

    def _document(self, binding: ResolvedMcp, doc: dict) -> dict:
        seen = datetime.now(UTC)
        updated = datetime.fromisoformat(doc["updated_at"])
        stale = seen - updated.replace(tzinfo=updated.tzinfo or UTC) > timedelta(days=binding.provider.kb_stale_days)
        self.references[binding.name, doc["doc_id"]] = ExternalReference(
            provider_id=binding.resource.provider_id,
            resource_id=binding.name,
            doc_id=doc["doc_id"],
            doc_version=doc["doc_version"],
            title=doc["title"],
            observed_at=seen.isoformat(),
            stale=stale,
        )
        return {**doc, "trust_level": "reference_only", "staleness_warning": stale}


@asynccontextmanager
async def open_bridge(scope: AgentToolScope):
    if not scope.bindings:
        yield [], {}
        return

    key = secrets.token_urlsafe(32)
    active: set[asyncio.Task] = set()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        active.add(task)
        try:
            async with asyncio.timeout(4):
                raw = json.loads(await reader.readline())
            if not isinstance(raw, dict) or not isinstance(raw.get("key"), str) or not secrets.compare_digest(raw["key"], key):
                return
            try:
                if raw["method"] == "list":
                    response = {"tools": scope.list_tools(raw["resource"])}
                elif raw["method"] == "call" and isinstance(raw.get("arguments"), dict):
                    response = await scope.call(raw["resource"], raw["tool"], raw["arguments"])
                else:
                    raise McpOperationError("ERR_INVALID_PARAMS", "Unknown bridge method")
            except McpOperationError as exc:
                response = {"ok": False, "error_code": exc.code, "message": str(exc)}
            writer.write(json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n")
            await writer.drain()
        except (TimeoutError, ValueError, KeyError, TypeError, OSError):
            return
        finally:
            active.discard(task)
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, limit=_BRIDGE_LIMIT)
    port = server.sockets[0].getsockname()[1]
    endpoints = [
        ProxyEndpoint(f"af_{name}", sys.executable, ["-I", "-m", "agentforge.mcp_runtime.proxy", name], binding.allowed_tools)
        for name, binding in scope.bindings.items()
    ]
    async with server:
        try:
            yield endpoints, {BRIDGE_PORT: str(port), BRIDGE_KEY: key}
        finally:
            outstanding = list(active)
            for task in outstanding:
                task.cancel()
            if outstanding:
                await asyncio.gather(*outstanding, return_exceptions=True)
