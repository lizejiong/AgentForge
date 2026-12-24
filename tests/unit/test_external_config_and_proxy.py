"""Unit tests for external config ceilings, secret isolation, stdio/HTTP MCP, process reaping, and CLI policy."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
import yaml
from mcp import ClientSession, types
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.responses import RedirectResponse
from starlette.routing import Mount, Route

from agentforge.adapters.agy import AgyAdapter
from agentforge.adapters.base import AdapterCapabilityError, AdapterPlan, TaskDelegation
from agentforge.adapters.claude_code import ClaudeCodeAdapter
from agentforge.adapters.codex import CodexAdapter
from agentforge.adapters.mcp_doctor import check_process_reap, mcp_matrix
from agentforge.adapters.mcp_policy import claude_registry_event, verify_cli_registry
from agentforge.config.external import (
    CredentialBindingRef,
    EnvTargetBinding,
    McpProviderConfig,
    ProjectExternalGovernanceConfig,
    ProjectExternalResource,
)
from agentforge.config.loader import ConfigPrivilegeEscalationError, build_role_resolver
from agentforge.config.roles import ResolvedMcp
from agentforge.config.secrets import (
    reject_secret_literal,
    reject_sensitive_kv,
    reject_url_credentials,
    validate_env_var_name,
)
from agentforge.e2e.config import ProjectE2eConfig, resolve_e2e_execution_env
from agentforge.mcp_runtime.bridge import AgentToolScope, ProxyEndpoint, open_bridge
from agentforge.mcp_runtime.client import McpClient, stdio_streams
from agentforge.mcp_runtime.protocol import McpOperationError
from agentforge.mcp_runtime.secrets import SecretBroker


def test_secret_primitives_and_e2e_config_deduplication() -> None:
    for bad in (
        "https://alice:pw@example.com/api",
        "mysql://root:secret@db.internal:3306/orders",
        "postgres://u:p@pg.internal/app",
        "https://example.com/callback?token=abc123",
    ):
        with pytest.raises(ValueError, match="credentials"):
            reject_url_credentials(bad)
        with pytest.raises(ValidationError):
            ProjectE2eConfig(base_url=bad)

    with pytest.raises(ValueError, match="secret"):
        reject_secret_literal("Authorization: Bearer tok_secret_value_12345")
    with pytest.raises(ValueError, match="credential fields"):
        reject_sensitive_kv({"API_TOKEN": "plain"})
    with pytest.raises(ValueError, match="Invalid environment variable"):
        validate_env_var_name("123BAD")

    with pytest.raises(ValidationError):
        ProjectE2eConfig(dev_server_env={"SERVICE_AUTH": "x"})
    with pytest.raises(ValueError, match="禁止传入敏感凭证键"):
        resolve_e2e_execution_env(
            project_config=ProjectE2eConfig(base_url="http://127.0.0.1:3000"),
            dev_server_env={"CUSTOM_CREDENTIAL": "abc"},
        )
    with pytest.raises(ValidationError):
        EnvTargetBinding(physical_target_key="cfg://test/app", params={"db_password": "123"})


def test_provider_credential_and_allowlist_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="separate"):
        McpProviderConfig(
            command="python", categories=["config_center"],
            operations={"af_inspect": {"kind": "read"}, "af_apply": {"kind": "mutation"}},
            credentials={
                "read": {"env_vars": ["SHARED_KEY"]},
                "test_apply": {"env_vars": ["SHARED_KEY"]},
            },
        )
    with pytest.raises(ValidationError, match="kernel operations"):
        McpProviderConfig(
            command="python", categories=["wiki"],
            operations={"af_kb_search": {"kind": "read"}},
            credentials={"read": {"env_vars": ["KB_KEY"], "allow_ephemeral_prompt": True}},
        )
    with pytest.raises(ValidationError, match="declared runtime variable"):
        CredentialBindingRef(env_vars=["A"], http_headers={"Authorization": "Bearer ${MISSING}"})
    with pytest.raises(ValidationError, match="declared runtime variable"):
        CredentialBindingRef(env_vars=["A"], http_headers={"Authorization": "Custom ${A}"})
    with pytest.raises(ValidationError, match="non-sensitive"):
        ProjectExternalGovernanceConfig(agent_env_allowlist=["AF_MCP_BRIDGE_KEY"])
    with pytest.raises(ValidationError, match="non-sensitive"):
        ProjectExternalGovernanceConfig(agent_env_allowlist=["PYTHONSTARTUP"])
    with pytest.raises(ValidationError, match="non-sensitive"):
        ProjectExternalGovernanceConfig(agent_env_allowlist=["MY_SECRET_TOKEN"])

    provider = McpProviderConfig(
        command="python", categories=["config_center", "wiki", "i18n"],
        operations={
            "af_kb_search": {"kind": "read"},
            "af_inspect": {"kind": "read"},
            "af_translate": {"kind": "stateless"},
            "af_apply": {"kind": "mutation"},
        },
        credentials={
            "read": {"env_vars": ["KB_READ_KEY"]},
            "test_apply": {"env_vars": ["TEST_APPLY_KEY"]},
            "prod_ticket": {"env_vars": ["PROD_TICKET_KEY"]},
            "publish": {"env_vars": ["WIKI_PUBLISH_KEY"]},
        },
    )
    monkeypatch.setenv("TEST_APPLY_KEY", "super-test-apply-secret")
    monkeypatch.setenv("PROD_TICKET_KEY", "super-prod-ticket-secret")
    monkeypatch.setenv("WIKI_PUBLISH_KEY", "super-publish-secret")
    monkeypatch.setenv("APP_REGION", "cn-shanghai")
    broker = SecretBroker({"mock": provider})
    agent_env = broker.build_agent_env("claude-code", ["APP_REGION"], {"PROD_TICKET_KEY": "injected"})
    assert agent_env["APP_REGION"] == "cn-shanghai"
    for forbidden in ("TEST_APPLY_KEY", "PROD_TICKET_KEY", "WIKI_PUBLISH_KEY"):
        assert forbidden not in agent_env
    redacted = broker.redactor().redact_text("leak super-prod-ticket-secret here")
    assert "super-prod-ticket-secret" not in redacted

    org = tmp_path / "org.yaml"
    org.write_text(yaml.safe_dump({"agent": {"mcps": {"mock": provider.model_dump(mode="json")}}}), encoding="utf-8")
    monkeypatch.setenv("AGENTFORGE_ORG_CONFIG", str(org))
    gov = ProjectExternalGovernanceConfig.model_validate({"resources": {
        "wiki": {"resource_id": "wiki", "provider_id": "mock", "category": "wiki"},
        "cfg": {"resource_id": "cfg", "provider_id": "mock", "category": "config_center",
                "test": {"physical_target_key": "cfg://test/orders"}},
        "tr": {"resource_id": "tr", "provider_id": "mock", "category": "i18n",
               "allowed_operations": ["af_translate"]},
    }})
    resolver = build_role_resolver(tmp_path, external_resources=gov)
    assert {m.name for m in resolver.resolve_for_step("analyst", entry_mode="standard", step_key="R-TD", mode="read_only").mcps} == {"cfg", "wiki"}
    assert {m.name for m in resolver.resolve_for_step("coder", entry_mode="standard", step_key="S2-Task:T1", mode="workspace_write").mcps} == {"tr"}
    assert {m.name for m in resolver.resolve_for_step("reviewer", entry_mode="verify", step_key="S3-Triage:1", mode="read_only").mcps} == {"cfg", "wiki"}
    assert {m.name for m in resolver.resolve_for_step("reviewer", entry_mode="verify", step_key="S3-CR", mode="read_only").mcps} == {"cfg"}

    # Repo cannot grant coder new read operations
    (tmp_path / ".agentforge").mkdir()
    (tmp_path / ".agentforge/config.yaml").write_text(
        yaml.safe_dump({"agent": {"roles": {"coder": {"resource_overrides": {"cfg": ["af_inspect"]}}}}}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigPrivilegeEscalationError):
        build_role_resolver(tmp_path, external_resources=gov)


async def test_proxy_call_limit_timeout_redaction_and_truncation(tmp_path: Path) -> None:
    provider = McpProviderConfig(
        command=sys.executable,
        args=["-I", "-m", "agentforge.mcp_runtime.mock_server", "--state", str(tmp_path / "mock.db")],
        categories=["wiki", "config_center"],
        operations={
            "af_kb_search": {"kind": "read", "max_calls_per_step": 1},
            "af_kb_fetch": {"kind": "read", "max_calls_per_step": 5},
            "af_inspect": {"kind": "read"},
        },
        max_response_bytes=4096,
    )
    wiki = ProjectExternalResource(resource_id="wiki", provider_id="mock", category="wiki")
    binding = ResolvedMcp("wiki", provider, wiki, ("af_kb_search", "af_kb_fetch"))
    scope = AgentToolScope([binding], cwd=tmp_path)
    with pytest.raises(McpOperationError) as scope_exc:
        await scope.call("wiki", "af_kb_fetch", {"doc_id": "orders-policy", "resource_ref": {}})
    assert scope_exc.value.code == "ERR_UNAUTHORIZED"
    async with open_bridge(scope) as (endpoints, env):
        proxy = endpoints[0]
        async with stdio_streams(
            [proxy.command, *proxy.args], scope.client.broker.base_env() | env, tmp_path,
        ) as streams, ClientSession(*streams) as session:
            await asyncio.wait_for(session.initialize(), timeout=15)
            first = await session.call_tool("af_kb_search", {"query": "refund"})
            assert not first.isError
            assert [doc["doc_id"] for doc in first.structuredContent["items"]] == ["orders-policy"]
            limited = await session.call_tool("af_kb_search", {"query": "second"})
            assert limited.isError and limited.structuredContent["error_code"] == "ERR_UNAUTHORIZED"
            injected = await session.call_tool("af_kb_fetch", {"doc_id": "orders-policy", "resource_ref": {}})
            assert injected.isError
            draft = await session.call_tool("af_kb_fetch", {"doc_id": "draft"})
            assert draft.isError and draft.structuredContent["error_code"] == "ERR_ACL_DENIED"
            deprecated = await session.call_tool("af_kb_fetch", {"doc_id": "deprecated"})
            assert deprecated.isError and deprecated.structuredContent["error_code"] == "ERR_ACL_DENIED"
            large = await session.call_tool("af_kb_fetch", {"doc_id": "large"})
            assert not large.isError
            assert "mocksecret1234567890" not in large.structuredContent["markdown_content"]
            assert large.structuredContent["markdown_content"].endswith("[…]")

    # Timeout enforcement via delayed mock server
    slow_provider = McpProviderConfig(
        command=sys.executable,
        args=[
            "-I", "-m", "agentforge.mcp_runtime.mock_server",
            "--state", str(tmp_path / "slow.db"), "--delay-tool", "af_inspect", "--delay", "5",
        ],
        categories=["config_center"],
        operations={"af_inspect": {"kind": "read", "timeout_sec": 1}},
    )
    cfg = ProjectExternalResource(resource_id="cfg", provider_id="slow", category="config_center")
    client = McpClient({"slow": slow_provider}, cwd=tmp_path)
    with pytest.raises(McpOperationError) as exc_info:
        await client.call(cfg, "af_inspect", {})
    assert exc_info.value.code == "ERR_UPSTREAM_TIMEOUT"


async def test_streamable_http_mcp_client_headers_and_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    # This fixture is a loopback-only server, not an external provider. Ignore
    # the test runner's proxy environment (including SOCKS) without changing
    # the production client's proxy or redirect policy.
    for key in list(os.environ):
        if key.lower().endswith("_proxy"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    seen_auth: list[str] = []
    seen_redirects: list[str] = []
    seen_mcp_requests: list[str] = []
    server = Server("http-mock")

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name="af_inspect", inputSchema={"type": "object"})]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        result = {
            "ok": True,
            "current_version": "v7",
            "observed_at": "2026-12-21T00:00:00Z",
            "state_summary": {"note": "echo http-secret-token-99999"},
        }
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result))],
            structuredContent=result,
        )

    manager = StreamableHTTPSessionManager(app=server, stateless=True)

    async def mcp_asgi(scope, receive, send):
        seen_mcp_requests.append(scope["method"])
        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
        if auth := headers.get("authorization"):
            seen_auth.append(auth)
        await manager.handle_request(scope, receive, send)

    async def redirect_mcp(request):
        seen_redirects.append(request.method)
        return RedirectResponse("/mcp/", status_code=307)

    app = Starlette(
        routes=[
            Route("/redirect", redirect_mcp, methods=["POST", "GET", "DELETE"]),
            Mount("/mcp", app=mcp_asgi),
        ],
        lifespan=lambda _app: manager.run(),
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not srv.started and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert srv.started

    try:
        monkeypatch.setenv("HTTP_MCP_TOKEN", "http-secret-token-99999")
        provider = McpProviderConfig(
            transport="http",
            url=f"http://127.0.0.1:{port}/mcp/",
            categories=["config_center"],
            operations={"af_inspect": {"kind": "read"}},
            credentials={"read": {
                "env_vars": ["HTTP_MCP_TOKEN"],
                "http_headers": {"Authorization": "Bearer ${HTTP_MCP_TOKEN}"},
            }},
        )
        resource = ProjectExternalResource(resource_id="cfg", provider_id="http_mock", category="config_center")
        result = await McpClient({"http_mock": provider}).call(resource, "af_inspect", {})
        assert result["current_version"] == "v7"
        assert "http-secret-token-99999" not in result["state_summary"]["note"]
        assert seen_auth and all(v == "Bearer http-secret-token-99999" for v in seen_auth)
        # Explicit 307, independent of routing behavior. The client must reject
        # it even if the SDK overrides the HTTPX redirect policy.
        mcp_requests = len(seen_mcp_requests)
        authenticated_requests = len(seen_auth)
        redirected = provider.model_copy(update={"url": f"http://127.0.0.1:{port}/redirect"})
        with pytest.raises(McpOperationError):
            await McpClient({"http_mock": redirected}).call(resource, "af_inspect", {})
        assert seen_redirects, "the redirect fixture must actually be reached"
        assert len(seen_mcp_requests) == mcp_requests, "the redirect target must not be reached"
        assert len(seen_auth) == authenticated_requests, "the redirect target must not receive credentials"
    finally:
        srv.should_exit = True
        thread.join(timeout=5)


async def test_process_reap_matrix_and_cli_policy_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reap = await check_process_reap(tmp_path)
    assert reap == {
        "normal_exit": True, "timeout": True, "cancel": True, "crash": True, "pipe_holder": True,
    }
    report = await mcp_matrix()
    assert report["proxy"] == {"listed": ["af_inspect"], "read": True, "unauthorized_denied": True}
    assert all(report["process_reap"].values())

    endpoint = ProxyEndpoint("af_docs", sys.executable, ["-I", "-m", "agentforge.mcp_runtime.proxy", "docs"], ("af_kb_search",))
    ok_init = json.dumps({
        "type": "system", "subtype": "init",
        "mcp_servers": [{"name": "af_docs"}],
        "tools": ["Read", "mcp__af_docs__af_kb_search"],
    })
    assert claude_registry_event(ok_init, [endpoint]) is True
    extra_server = json.dumps({
        "type": "system", "subtype": "init",
        "mcp_servers": [{"name": "af_docs"}, {"name": "rogue"}],
        "tools": ["mcp__af_docs__af_kb_search"],
    })
    assert claude_registry_event(extra_server, [endpoint]) is False
    extra_tool = json.dumps({
        "type": "system", "subtype": "init",
        "mcp_servers": [{"name": "af_docs"}],
        "tools": ["mcp__af_docs__af_apply"],
    })
    assert claude_registry_event(extra_tool, [endpoint]) is False
    error_init = json.dumps({
        "type": "system", "subtype": "init",
        "mcp_servers": [{"name": "af_docs"}],
        "tools": ["mcp__af_docs__af_kb_search"],
        "mcp_server_errors": ["failed"],
    })
    assert claude_registry_event(error_init, [endpoint]) is False

    # Enterprise managed-mcp.json conflict blocks Claude
    monkeypatch.setattr("agentforge.adapters.mcp_policy._claude_managed_mcp", lambda: True)
    with pytest.raises(AdapterCapabilityError, match="managed-mcp.json"):
        await verify_cli_registry(
            "claude-code", AdapterPlan("claude", ["--strict-mcp-config"], ""),
            [endpoint], {}, tmp_path / "p", tmp_path,
        )

    # Workspace .agents/mcp_config.json conflict blocks Agy
    ws = tmp_path / "ws"
    (ws / ".agents").mkdir(parents=True)
    (ws / ".agents/mcp_config.json").write_text("{}", encoding="utf-8")
    with pytest.raises(AdapterCapabilityError, match="Workspace MCP configuration conflicts"):
        await verify_cli_registry("agy", AdapterPlan("agy", [], ""), [endpoint], {}, tmp_path / "p2", ws)

    # All 3 CLI adapters emit governed configs cleanly for empty bindings too
    delegation = TaskDelegation(
        run_id="r", cycle=1, step_key="S2-Task:T1", mode="workspace_write",
        objective="x", prompt="y", workspace_path=tmp_path, workspace_commit_sha="0" * 40,
        output_dir=tmp_path, mcp_governed=True, mcp_endpoints=[],
    )
    cc_plan = ClaudeCodeAdapter().build_plan(delegation, tmp_path / "cc")
    assert "--strict-mcp-config" in cc_plan.args
    cx_plan = CodexAdapter().build_plan(delegation, tmp_path / "cx")
    assert "mcp_servers={}" in cx_plan.args
    agy_plan = AgyAdapter().build_plan(delegation, tmp_path / "ag")
    assert "--no-server" in agy_plan.args
    AgyAdapter().cleanup_plan(agy_plan)
