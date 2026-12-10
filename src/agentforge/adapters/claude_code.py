"""Built-in Claude Code CLI adapter (TD §3.4, TD-AF-002)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any

from agentforge.adapters.base import (
    AdapterPlan,
    AgentAdapter,
    CapabilityMatrix,
    ParsedEvent,
    TaskDelegation,
    UsageTelemetry,
)
from agentforge.config.roles import ResolvedMcp


def _build_claude_mcp_config(mcps: list[ResolvedMcp], work_tmp_dir: Path) -> tuple[Path, list[str]]:
    """Materialize isolated per-invocation Claude MCP config and compute allowed tool patterns."""
    servers: dict[str, Any] = {}
    allowed_patterns: list[str] = []
    for mcp in mcps:
        cfg = mcp.config
        env_map = {k: os.environ[k] for k in cfg.env_passthrough if k in os.environ}
        if cfg.transport == "stdio":
            entry: dict[str, Any] = {"command": cfg.command, "args": list(cfg.args)}
            if env_map:
                entry["env"] = env_map
        else:
            entry = {"type": "http", "url": cfg.url}
        servers[mcp.name] = entry

        if cfg.allowed_tools:
            for tool in cfg.allowed_tools:
                allowed_patterns.append(f"mcp__{mcp.name}__{tool}")
        else:
            allowed_patterns.append(f"mcp__{mcp.name}__*")

    work_tmp_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = work_tmp_dir / "claude_mcp_config.json"
    cfg_path.write_text(json.dumps({"mcpServers": servers}, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg_path, allowed_patterns


class ClaudeCodeAdapter(AgentAdapter):
    cli_name = "claude-code"

    def __init__(self, binary: str = "claude") -> None:
        self.binary = binary

    async def detect_capabilities(self) -> CapabilityMatrix:
        resolved = shutil.which(self.binary)
        if not resolved:
            return CapabilityMatrix(
                cli_name=self.cli_name,
                cli_version="not-installed",
                installed=False,
                authenticated=False,
                auth_detail="claude binary not found on PATH",
                read_only_enforced=False,
                structured_output=False,
                session_resume=False,
                stream_progress=False,
                cost_telemetry=False,
                model_selection=False,
                reasoning_effort=False,
                mcp_scoping=False,
            )

        version = "unknown"
        try:
            proc = await asyncio.create_subprocess_exec(
                resolved,
                "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                close_fds=True,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=5)
            ver_txt = (out or err).decode("utf-8", errors="replace").strip()
            if ver_txt:
                version = ver_txt.splitlines()[0].strip()
        except Exception:
            pass

        authenticated = False
        auth_detail = "not authenticated"
        if os.environ.get("ANTHROPIC_API_KEY"):
            authenticated = True
            auth_detail = "ANTHROPIC_API_KEY present"
        else:
            try:
                proc = await asyncio.create_subprocess_exec(
                    resolved,
                    "auth",
                    "status",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    close_fds=True,
                )
                out, err = await asyncio.wait_for(proc.communicate(), timeout=5)
                raw = out.decode("utf-8", errors="replace").strip()
                if proc.returncode == 0:
                    authenticated = True
                    try:
                        data = json.loads(raw)
                        method = data.get("authMethod") or data.get("loggedIn") or "authenticated"
                        auth_detail = f"claude auth: {method}"
                    except json.JSONDecodeError:
                        auth_detail = raw[:120] or "claude auth status ok"
                else:
                    auth_detail = (err or out).decode("utf-8", errors="replace").strip()[:120] or "unauthenticated"
            except Exception as exc:
                auth_detail = f"auth status check failed: {exc}"

        read_only_ok = False
        structured_ok = False
        model_ok = False
        effort_ok = False
        mcp_scoping_ok = False
        try:
            proc = await asyncio.create_subprocess_exec(
                resolved,
                "--help",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                close_fds=True,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
            help_text = out.decode("utf-8", errors="replace")
            read_only_ok = "--disallowedTools" in help_text and "--allowedTools" in help_text
            structured_ok = "--json-schema" in help_text
            model_ok = "--model" in help_text
            effort_ok = "--effort" in help_text
            mcp_scoping_ok = "--mcp-config" in help_text and "--strict-mcp-config" in help_text
        except Exception:
            pass

        return CapabilityMatrix(
            cli_name=self.cli_name,
            cli_version=version,
            installed=True,
            authenticated=authenticated,
            auth_detail=auth_detail,
            read_only_enforced=read_only_ok,
            structured_output=structured_ok,
            session_resume=True,
            stream_progress=True,
            cost_telemetry=True,
            model_selection=model_ok,
            reasoning_effort=effort_ok,
            mcp_scoping=mcp_scoping_ok,
        )

    def build_plan(self, delegation: TaskDelegation, work_tmp_dir: Path) -> AdapterPlan:
        args: list[str] = [
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            "dontAsk",
        ]

        if delegation.model:
            args.extend(["--model", delegation.model])
        if delegation.reasoning_effort:
            effort = "max" if delegation.reasoning_effort == "xhigh" else delegation.reasoning_effort
            args.extend(["--effort", effort])

        mcp_allowed: list[str] = []
        if delegation.allowed_mcps:
            mcp_cfg_path, mcp_allowed = _build_claude_mcp_config(delegation.allowed_mcps, work_tmp_dir)
            args.extend(["--mcp-config", str(mcp_cfg_path), "--strict-mcp-config"])

        if delegation.mode == "read_only":
            allowed_tools = ["Read", "Glob", "Grep"]
            if delegation.output_schema is not None:
                allowed_tools.append("StructuredOutput")
            allowed_tools.extend(mcp_allowed)
            disallowed_tools = ["Edit", "Write", "NotebookEdit", "Bash"]
            if not delegation.allowed_mcps:
                disallowed_tools.append("mcp__*")
            args.extend(
                [
                    "--allowedTools",
                    ",".join(allowed_tools),
                    "--disallowedTools",
                    ",".join(disallowed_tools),
                ]
            )
            if delegation.output_schema is not None:
                args.extend(["--json-schema", json.dumps(delegation.output_schema, ensure_ascii=False)])
        else:
            allowed_tools = ["Read", "Glob", "Grep", "Edit", "Write", "NotebookEdit", "Bash", *mcp_allowed]
            args.extend(["--allowedTools", ",".join(allowed_tools)])
            if not delegation.allowed_mcps:
                args.extend(["--disallowedTools", "mcp__*"])

        if delegation.max_budget_usd is not None:
            args.extend(["--max-budget-usd", str(delegation.max_budget_usd)])

        extra_dirs: list[Path] = list(delegation.read_only_dirs)
        ws_resolved = delegation.workspace_path.resolve()
        for img in delegation.image_paths:
            parent = img.resolve().parent
            if parent != ws_resolved and not parent.is_relative_to(ws_resolved) and parent not in extra_dirs:
                extra_dirs.append(parent)
        for ro_dir in extra_dirs:
            args.extend(["--add-dir", str(ro_dir)])

        resumed = False
        if delegation.session_id_to_resume:
            args.extend(["--resume", delegation.session_id_to_resume])
            resumed = True

        return AdapterPlan(
            program=self.binary,
            args=args,
            stdin_text=delegation.prompt,
            session_resumed=resumed,
        )

    def parse_line(self, line: str) -> ParsedEvent | None:
        raw = line.strip()
        if not raw or not raw.startswith("{"):
            return None
        try:
            obj: dict[str, Any] = json.loads(raw)
        except json.JSONDecodeError:
            return None

        ev_type = str(obj.get("type") or "")
        subtype = str(obj.get("subtype") or "")

        if ev_type == "system" and subtype == "init":
            return ParsedEvent(
                event_type="system.init",
                session_id=obj.get("session_id"),
                progress_text="Session initialized",
            )

        if ev_type == "assistant":
            msg = obj.get("message") or {}
            content = msg.get("content")
            snippet = None
            if isinstance(content, list):
                texts = [
                    str(c.get("text", ""))
                    for c in content
                    if isinstance(c, dict) and c.get("type") == "text" and c.get("text")
                ]
                if texts:
                    snippet = texts[-1][:200]
            return ParsedEvent(
                event_type="assistant",
                session_id=obj.get("session_id"),
                progress_text=snippet,
            )

        if ev_type == "result":
            usage_raw = obj.get("usage") or {}
            cost = obj.get("total_cost_usd")
            usage = UsageTelemetry(
                input_tokens=usage_raw.get("input_tokens"),
                output_tokens=usage_raw.get("output_tokens"),
                cost_usd=float(cost) if cost is not None else None,
            )
            is_error = bool(obj.get("is_error"))
            structured = obj.get("structured_output")
            if structured is not None and not isinstance(structured, dict):
                structured = None
            result_text = obj.get("result")
            if not isinstance(result_text, str):
                result_text = json.dumps(result_text, ensure_ascii=False) if result_text is not None else None

            if structured is None and result_text and result_text.strip().startswith("{"):
                try:
                    maybe = json.loads(result_text.strip())
                    if isinstance(maybe, dict):
                        structured = maybe
                except json.JSONDecodeError:
                    pass

            return ParsedEvent(
                event_type="result",
                session_id=obj.get("session_id"),
                structured_output=structured,
                text_output=result_text,
                usage=usage,
                is_final=True,
                error_text=(result_text or "Claude CLI reported is_error=true") if is_error else None,
            )

        return None
