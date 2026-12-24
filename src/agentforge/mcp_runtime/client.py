"""Kernel MCP client using the same process-tree lifecycle as other managed commands."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Mapping
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import anyio
import httpx
from mcp import ClientSession
from mcp import types as mcp_types
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.message import SessionMessage

from agentforge.config.external import CredentialScope, McpProviderConfig, ProjectExternalResource
from agentforge.config.secrets import sensitive_name
from agentforge.kernel import process
from agentforge.kernel.redactor import REDACTED, Redactor
from agentforge.mcp_runtime.protocol import McpOperationError, validate_arguments, validate_result

_MAX_FRAME_BYTES = 2 * 1024 * 1024


@asynccontextmanager
async def stdio_streams(command: list[str], env: dict[str, str], cwd: Path):
    receive_send, receive = anyio.create_memory_object_stream(0)
    send, send_receive = anyio.create_memory_object_stream(0)
    child = await process.spawn(
        *command, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=subprocess.DEVNULL,
        limit=_MAX_FRAME_BYTES, close_fds=True,
    )

    async def read() -> None:
        async with receive_send:
            while line := await child.stdout.readline():
                try:
                    message = mcp_types.JSONRPCMessage.model_validate_json(line)
                except ValueError:
                    await receive_send.send(McpOperationError("ERR_INTERNAL", "Invalid MCP stdio frame"))
                    return
                await receive_send.send(SessionMessage(message))

    async def write() -> None:
        async with send_receive:
            async for message in send_receive:
                line = message.message.model_dump_json(by_alias=True, exclude_none=True)
                child.stdin.write((line + "\n").encode("utf-8"))
                with suppress(BrokenPipeError, ConnectionResetError):
                    await child.stdin.drain()

    try:
        async with anyio.create_task_group() as group, receive, send:
            group.start_soon(read)
            group.start_soon(write)
            try:
                yield receive, send
            finally:
                group.cancel_scope.cancel()
    finally:
        child.stdin.close()
        process.signal_group(child.pid, force=True)
        process.release(child.pid)
        with suppress(TimeoutError):
            await asyncio.wait_for(child.wait(), 3)


def _clean(value, redactor: Redactor, fields: set[str]):
    if isinstance(value, dict):
        return {
            redactor.redact_text(key): REDACTED
            if key.casefold() in fields or sensitive_name(key) and key not in {"lease_token"}
            else _clean(item, redactor, fields)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_clean(item, redactor, fields) for item in value]
    return redactor.redact_text(value) if isinstance(value, str) else value


class McpClient:
    def __init__(self, providers: Mapping[str, McpProviderConfig], *, cwd: Path | None = None) -> None:
        from agentforge.mcp_runtime.secrets import SecretBroker

        self.providers = providers
        self.cwd = cwd or Path.home()
        self.broker = SecretBroker(providers)

    @asynccontextmanager
    async def _session(self, provider, env, headers, timeout: float):
        if provider.transport == "stdio":
            async with stdio_streams([provider.command, *provider.args], env, self.cwd) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    yield session
        else:
            async def reject_redirect(response: httpx.Response) -> None:
                # The MCP SDK may follow redirects itself, regardless of HTTPX's
                # follow_redirects setting. Reject them before either layer can
                # issue another request to an unconfigured endpoint.
                if response.is_redirect:
                    raise httpx.HTTPStatusError(
                        "MCP HTTP redirect rejected", request=response.request, response=response,
                    )

            def http_factory(headers=None, timeout=None, auth=None):
                return httpx.AsyncClient(
                    headers=headers, timeout=timeout, auth=auth, follow_redirects=False,
                    event_hooks={"response": [reject_redirect]},
                )

            async with streamablehttp_client(
                provider.url, headers=headers, timeout=timeout, sse_read_timeout=timeout,
                httpx_client_factory=http_factory,
            ) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session

    async def call(
        self,
        resource: ProjectExternalResource,
        tool: str,
        arguments: dict,
        *,
        environment: str = "test",
        scope: CredentialScope = "read",
        ephemeral: Mapping[str, str] | None = None,
        agent: bool = False,
    ) -> dict:
        provider = self.providers.get(resource.provider_id)
        if provider is None or tool not in provider.operations or tool not in resource.tools(provider):
            raise McpOperationError("ERR_UNAUTHORIZED", f"Operation {tool} is not authorized for this resource")
        spec = provider.operations[tool]
        if (spec.kind == "mutation" and scope == "read") or (agent and scope != "read"):
            raise McpOperationError("ERR_UNAUTHORIZED", "The requested credential scope is invalid")
        payload = validate_arguments(tool, {**arguments, "resource_ref": resource.reference(environment)})
        env, headers, redactor = self.broker.resolve(provider, scope, ephemeral)
        timeout = spec.timeout_sec or provider.default_timeout_sec
        try:
            async with asyncio.timeout(timeout), self._session(provider, env, headers, timeout) as session:
                result = await session.call_tool(tool, payload)
            raw = result.structuredContent
            if raw is None and len(result.content) == 1 and isinstance(result.content[0], mcp_types.TextContent):
                raw = json.loads(result.content[0].text)
            if not isinstance(raw, dict):
                raise McpOperationError("ERR_INTERNAL", "Provider did not return a structured result")
            if result.isError and raw.get("ok") is not False:
                raise McpOperationError("ERR_INTERNAL", f"Provider rejected {tool}")
            cleaned = _clean(raw, redactor, {f.casefold() for f in spec.redact_fields})
            self._bound_response(cleaned, provider.max_response_bytes, agent=agent)
            return validate_result(tool, cleaned)
        except TimeoutError:
            raise McpOperationError("ERR_UPSTREAM_TIMEOUT", f"{tool} timed out", retryable=True) from None
        except McpOperationError:
            raise
        except Exception:
            raise McpOperationError("ERR_INTERNAL", f"Could not complete {tool}", retryable=True) from None

    @staticmethod
    def _bound_response(result: dict, limit: int, *, agent: bool) -> None:
        if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) <= limit:
            return
        if agent:
            for record in (result.get("items", []) if isinstance(result.get("items"), list) else []) + [result]:
                if not isinstance(record, dict):
                    continue
                for key in ("markdown_content", "snippet", "translated_text"):
                    if isinstance(record.get(key), str):
                        record[key] = record[key].encode("utf-8")[: max(80, limit // 80)].decode("utf-8", "ignore") + " […]"
            if isinstance(result.get("state_summary"), dict):
                result["state_summary"] = {"truncated": True}
        if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > limit:
            raise McpOperationError("ERR_INTERNAL", "Provider response exceeds the configured size limit")
