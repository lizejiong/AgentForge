"""Offline MCP scope probes for configured CLI binaries and the actual stdio proxy."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession

from agentforge.adapters.base import TaskDelegation
from agentforge.adapters.codex import CodexAdapter
from agentforge.adapters.mcp_policy import verify_cli_registry
from agentforge.adapters.runner import get_adapter
from agentforge.config.external import McpProviderConfig, ProjectExternalResource
from agentforge.config.roles import ResolvedMcp
from agentforge.kernel.process import resolve_argv
from agentforge.mcp_runtime.bridge import AgentToolScope, open_bridge
from agentforge.mcp_runtime.client import stdio_streams
from agentforge.mcp_runtime.secrets import SecretBroker


async def _check_proxy(binding: ResolvedMcp, workspace: Path) -> dict:
    scope = AgentToolScope([binding], cwd=workspace)
    async with open_bridge(scope) as (endpoints, bridge_env):
        proxy = endpoints[0]
        env = SecretBroker({}).base_env() | bridge_env
        async with asyncio.timeout(25), stdio_streams([proxy.command, *proxy.args], env, workspace) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                allowed = {tool.name for tool in (await session.list_tools()).tools}
                read_result = await session.call_tool("af_inspect", {})
                denied = await session.call_tool("af_apply", {})
    return {"listed": sorted(allowed), "read": not read_result.isError, "unauthorized_denied": denied.isError}


async def mcp_matrix(codex_binary: Path | None = None) -> dict:
    with TemporaryDirectory(prefix="af-mcp-matrix-") as directory:
        root = Path(directory)
        provider = McpProviderConfig(
            command=sys.executable, args=["-I", "-m", "agentforge.mcp_runtime.mock_server", "--state", str(root / "mock.db")],
            categories=["config_center"],
            operations={"af_inspect": {"kind": "read"}, "af_apply": {"kind": "mutation"}},
        )
        resource = ProjectExternalResource(resource_id="probe", provider_id="mock", category="config_center")
        binding = ResolvedMcp("probe", provider, resource, ("af_inspect",))
        try:
            proxy = await _check_proxy(binding, root)
        except (TimeoutError, RuntimeError, OSError, ExceptionGroup) as exc:
            proxy = {"error": type(exc).__name__}
        checks = []
        for cli in ("claude-code", "codex", "agy"):
            adapter = CodexAdapter(str(codex_binary)) if cli == "codex" and codex_binary else get_adapter(cli)
            try:
                resolve_argv([adapter.binary])
            except (ValueError, OSError):
                checks.append({"cli": cli, "status": "unavailable", "registry_probes": []})
                continue
            probes = []
            for mode in ("read_only", "workspace_write"):
                for nonempty, resume in ((False, False), (True, False), (True, True)):
                    folder = root / f"{cli}-{mode}-{nonempty}-{resume}"
                    folder.mkdir()
                    scope = AgentToolScope([binding] if nonempty else [])
                    async with open_bridge(scope) as (endpoints, bridge_env):
                        delegation = TaskDelegation(
                            run_id="probe", cycle=1, step_key="R-McpProbe", mode=mode,
                            objective="Offline MCP policy probe", prompt="", workspace_path=folder,
                            workspace_commit_sha="0" * 40, output_dir=folder, mcp_endpoints=endpoints,
                            mcp_governed=True, session_id_to_resume="probe-session" if resume else None,
                        )
                        plan = adapter.build_plan(delegation, folder / "invocation")
                        try:
                            env = SecretBroker({}).base_env() | bridge_env
                            await verify_cli_registry(cli, plan, endpoints, env, folder / "profile", folder)
                            result = {"status": "registry_verified" if cli != "claude-code" else "strict_config_checked"}
                        except (RuntimeError, ValueError, OSError) as exc:
                            result = {"status": "blocked", "reason": str(exc)}
                        finally:
                            adapter.cleanup_plan(plan)
                    probes.append({"mode": mode, "bound": nonempty, "resume_argv": resume, **result})
            checks.append({"cli": cli, "status": "checked", "registry_probes": probes})
        return {"proxy": proxy, "adapters": checks}
