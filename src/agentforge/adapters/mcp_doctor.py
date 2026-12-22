"""Offline MCP scope probes for configured CLI binaries and the actual stdio proxy."""

from __future__ import annotations

import asyncio
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession

from agentforge.adapters.base import TaskDelegation
from agentforge.adapters.codex import CodexAdapter
from agentforge.adapters.mcp_policy import verify_cli_registry
from agentforge.adapters.runner import get_adapter
from agentforge.config.external import McpProviderConfig, ProjectExternalResource
from agentforge.config.roles import ResolvedMcp
from agentforge.kernel import process
from agentforge.kernel.process import resolve_argv
from agentforge.mcp_runtime.bridge import AgentToolScope, open_bridge
from agentforge.mcp_runtime.client import stdio_streams
from agentforge.mcp_runtime.secrets import SecretBroker


async def _wait_group_dead(pid: int, timeout: float = 3.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while process.group_alive(pid):
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.05)
    return True


async def _probe_reap_scenario(scenario: str, workspace: Path) -> bool:
    script = {
        "normal_exit": "import sys; sys.exit(0)",
        "timeout": "import time; time.sleep(30)",
        "cancel": "import time; time.sleep(30)",
        "crash": (
            "import os, subprocess, sys; "
            "subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)']); "
            "os._exit(2)"
        ),
        "pipe_holder": (
            "import subprocess, sys; "
            "subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)'], "
            "stdout=sys.stdout, stderr=sys.stderr); "
            "sys.exit(0)"
        ),
    }[scenario]
    child = await process.spawn(
        sys.executable, "-I", "-c", script,
        cwd=workspace, env=SecretBroker({}).base_env(),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, close_fds=True,
    )
    pid = child.pid
    try:
        if scenario == "normal_exit":
            await asyncio.wait_for(child.wait(), 5)
        elif scenario == "timeout":
            with suppress(TimeoutError):
                await asyncio.wait_for(child.wait(), 0.2)
            process.signal_group(pid, force=True)
        elif scenario == "cancel":
            waiter = asyncio.create_task(child.wait())
            await asyncio.sleep(0.15)
            waiter.cancel()
            with suppress(asyncio.CancelledError):
                await waiter
            process.signal_group(pid, force=True)
        else:
            # A descendant holding stdout/stderr pipes keeps asyncio's child.wait() pending until the group is killed.
            deadline = asyncio.get_running_loop().time() + 1.0
            while child.returncode is None and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.05)
            process.signal_group(pid, force=True)
        with suppress(TimeoutError):
            await asyncio.wait_for(child.wait(), 3)
        return await _wait_group_dead(pid)
    finally:
        process.signal_group(pid, force=True)
        process.release(pid)
        with suppress(TimeoutError):
            await asyncio.wait_for(child.wait(), 3)


async def check_process_reap(workspace: Path) -> dict[str, bool]:
    return {
        scenario: await _probe_reap_scenario(scenario, workspace)
        for scenario in ("normal_exit", "timeout", "cancel", "crash", "pipe_holder")
    }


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
        reap = await check_process_reap(root)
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
        return {"proxy": proxy, "process_reap": reap, "adapters": checks}
