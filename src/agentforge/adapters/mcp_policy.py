"""Prepare isolated CLI MCP registries and verify the effective local configuration."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from agentforge.adapters.base import AdapterCapabilityError, AdapterPlan
from agentforge.adapters.codex import _build_codex_mcp_override
from agentforge.kernel import process
from agentforge.mcp_runtime.bridge import ProxyEndpoint


def _claude_managed_mcp() -> bool:
    if os.name == "nt":
        locations = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "ClaudeCode",
                     Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "ClaudeCode"]
    else:
        locations = [Path("/etc/claude-code"), Path("/Library/Application Support/ClaudeCode")]
    for path in locations:
        if (path / "managed-mcp.json").exists():
            return True
        for file in (path / "managed-settings.json", *sorted((path / "managed-settings.d").glob("*.json"))):
            if file.is_file():
                try:
                    settings = json.loads(file.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    return True
                if isinstance(settings, dict) and any(
                    settings.get(key) for key in ("managedMcpServers", "allowManagedMcpServersOnly")
                ):
                    return True
    return False


def claude_registry_event(line: str, endpoints: list[ProxyEndpoint]) -> bool | None:
    try:
        frame = json.loads(line)
    except ValueError:
        return None
    if not isinstance(frame, dict) or (frame.get("type"), frame.get("subtype")) != ("system", "init"):
        return None
    servers = frame.get("mcp_servers")
    tools = frame.get("tools")
    if not isinstance(servers, list) or not isinstance(tools, list) or frame.get("mcp_server_errors"):
        return False
    names = {entry.get("name") for entry in servers if isinstance(entry, dict)}
    expected = {
        f"mcp__{endpoint.name}__{tool}"
        for endpoint in endpoints for tool in endpoint.allowed_tools
    }
    advertised = {tool for tool in tools if isinstance(tool, str) and tool.startswith("mcp__")}
    return names == {endpoint.name for endpoint in endpoints} and advertised <= expected


async def _list_config(args: list[str], env: dict[str, str], cwd: Path) -> str:
    child = None
    try:
        child = await process.spawn(
            *args, cwd=cwd, env=env, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, close_fds=True,
        )
        stdout, _ = await asyncio.wait_for(child.communicate(), 12)
        if child.returncode != 0:
            raise AdapterCapabilityError("CLI could not verify its scoped MCP registry")
        return stdout.decode("utf-8", errors="strict")
    except (TimeoutError, OSError, UnicodeError, ValueError):
        if child is not None:
            process.signal_group(child.pid, force=True)
            await child.communicate()
        raise AdapterCapabilityError("CLI MCP configuration probe failed") from None
    finally:
        if child is not None:
            process.release(child.pid)


async def verify_cli_registry(
    cli: str, plan: AdapterPlan, endpoints: list[ProxyEndpoint],
    env: dict[str, str], profile: Path, workspace: Path,
) -> None:
    expected = {endpoint.name for endpoint in endpoints}
    if cli == "claude-code":
        if _claude_managed_mcp():
            raise AdapterCapabilityError("Claude Code managed-mcp.json conflicts with the scoped invocation")
        if "--strict-mcp-config" not in plan.args:
            raise AdapterCapabilityError("Claude Code strict MCP configuration is required")
        return

    if cli == "codex":
        profile.mkdir(parents=True, exist_ok=True)
        env["CODEX_HOME"] = str(profile)
        args = [plan.program, "-c", _build_codex_mcp_override(endpoints), "mcp", "list", "--json"]
        raw = await _list_config(args, env, workspace)
        try:
            enabled = {row["name"] for row in json.loads(raw) if row["enabled"]}
        except (KeyError, TypeError, ValueError):
            raise AdapterCapabilityError("Codex returned an invalid MCP registry") from None
    elif cli == "agy":
        for rel in (".agents/mcp_config.json", ".antigravitycli/mcp_config.json", ".gemini/config/mcp_config.json"):
            if (workspace / rel).exists():
                raise AdapterCapabilityError("Workspace MCP configuration conflicts with the Antigravity invocation")
        configuration = profile / ".gemini" / "config"
        configuration.mkdir(parents=True, exist_ok=True)
        (configuration / "mcp_config.json").write_text(json.dumps({"mcpServers": {
            item.name: {**item.stdio_config(), "includeTools": list(item.allowed_tools)}
            for item in endpoints
        }}), encoding="utf-8")
        env.update(HOME=str(profile), USERPROFILE=str(profile), GEMINI_CLI_HOME=str(profile))
        raw = await _list_config([plan.program, "mcp", "list"], env, workspace)
        enabled = {
            fields[0] for line in raw.splitlines()
            if len(fields := line.split()) >= 3 and fields[2] == "enabled"
        }
        if not enabled and raw.strip() != "No MCP servers configured.":
            raise AdapterCapabilityError("Antigravity returned an invalid MCP registry")
    elif not endpoints:
        return
    else:
        raise AdapterCapabilityError("CLI has no scoped MCP registry probe")
    if enabled != expected:
        raise AdapterCapabilityError("CLI loaded a different MCP server set than the authorized proxies")
