"""Built-in OpenAI Codex CLI adapter (TD §3.5)."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from agentforge.adapters.base import (
    AdapterPlan,
    AgentAdapter,
    CapabilityMatrix,
    ParsedEvent,
    TaskDelegation,
    UsageTelemetry,
)
from agentforge.kernel.command_runner import run_shell_command


async def _probe_bundled_sandbox(binary: Path) -> str | None:
    for name in ("codex-code-mode-host", "codex-exec-server"):
        if not os.access(binary.with_name(name), os.X_OK):
            return f"Codex 运行组件缺失或不可执行：{name}"

    with TemporaryDirectory(prefix="af-codex-probe-") as directory:
        workspace = Path(directory)
        expected = "agentforge-sandbox-probe\n"
        (workspace / "probe.txt").write_text(expected, encoding="utf-8")
        command = shlex.join([
            str(binary), "--sandbox", "read-only", "sandbox", "--", "/bin/cat", "probe.txt",
        ])
        try:
            result = await run_shell_command(command, cwd=workspace, timeout_sec=5)
        except OSError as exc:
            return f"Codex 文件沙箱无法启动：{exc}"
        if result.exit_code == 0 and result.stdout == expected:
            return None
        detail = result.stderr.strip()[:300] or "未能读取探测文件"
        if result.timed_out:
            detail = "读取探测文件超时"
        return f"Codex 文件沙箱检查失败：{detail}"


class CodexAdapter(AgentAdapter):
    cli_name = "codex"

    def __init__(self, binary: str = "codex") -> None:
        self.binary = binary

    async def detect_capabilities(self) -> CapabilityMatrix:
        resolved = shutil.which(self.binary)
        if not resolved:
            return CapabilityMatrix(
                cli_name=self.cli_name,
                cli_version="not-installed",
                installed=False,
                authenticated=False,
                auth_detail="codex binary not found on PATH",
                read_only_enforced=False,
                structured_output=False,
                session_resume=False,
                stream_progress=False,
                cost_telemetry=False,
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
        if os.environ.get("CODEX_API_KEY") or os.environ.get("OPENAI_API_KEY"):
            authenticated = True
            auth_detail = "CODEX_API_KEY / OPENAI_API_KEY present"
        else:
            try:
                proc = await asyncio.create_subprocess_exec(
                    resolved,
                    "login",
                    "status",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    close_fds=True,
                )
                out, err = await asyncio.wait_for(proc.communicate(), timeout=5)
                if proc.returncode == 0:
                    authenticated = True
                    auth_detail = (out or err).decode("utf-8", errors="replace").strip()[:120] or "codex login status ok"
                else:
                    auth_detail = (err or out).decode("utf-8", errors="replace").strip()[:120] or "unauthenticated"
            except Exception as exc:
                auth_detail = f"login status check failed: {exc}"

        read_only_ok = False
        structured_ok = False
        try:
            proc = await asyncio.create_subprocess_exec(
                resolved,
                "exec",
                "--help",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                close_fds=True,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
            help_text = out.decode("utf-8", errors="replace")
            read_only_ok = "--sandbox" in help_text
            structured_ok = "--output-schema" in help_text
        except Exception:
            pass

        sandbox_error = None
        if os.environ.get("AGENTFORGE_CODEX_BUNDLED") == "1":
            sandbox_error = await _probe_bundled_sandbox(Path(resolved).resolve())
            read_only_ok = sandbox_error is None

        return CapabilityMatrix(
            cli_name=self.cli_name,
            cli_version=version,
            installed=True,
            authenticated=authenticated,
            auth_detail=auth_detail,
            read_only_enforced=read_only_ok,
            sandbox_error=sandbox_error,
            structured_output=structured_ok,
            session_resume=True,
            stream_progress=True,
            cost_telemetry=True,
        )

    def build_plan(self, delegation: TaskDelegation, work_tmp_dir: Path) -> AdapterPlan:
        work_tmp_dir.mkdir(parents=True, exist_ok=True)
        out_file: Path | None = None
        schema_file: Path | None = None

        # TD §3.5: `codex exec resume` does not support -o / --output-schema (or attaching new -i images).
        # Downgrade to a fresh session whenever structured output or multimodal images must be attached.
        wants_resume = bool(delegation.session_id_to_resume)
        downgraded = False
        can_resume = wants_resume
        if wants_resume and (
            (delegation.mode == "read_only" and delegation.output_schema is not None)
            or bool(delegation.image_paths)
        ):
            can_resume = False
            downgraded = True

        sandbox = "read-only" if delegation.mode == "read_only" else "workspace-write"
        args: list[str] = ["-a", "never"]
        if delegation.mode == "read_only":
            # Explicitly block global MCP servers from ~/.codex/config.toml; never pass --trust
            args.extend(["-c", "mcp_servers={}"])

        args.extend(["exec", "-C", str(delegation.workspace_path), "--sandbox", sandbox, "--json"])
        if not (can_resume and delegation.session_id_to_resume):
            for ro_dir in delegation.read_only_dirs:
                args.extend(["--add-dir", str(ro_dir)])
            for img_path in delegation.image_paths:
                args.extend(["-i", str(img_path)])

        if can_resume and delegation.session_id_to_resume:
            args.extend(["resume", delegation.session_id_to_resume, "-"])
        else:
            if delegation.mode == "read_only":
                out_file = work_tmp_dir / "codex_output.txt"
                args.extend(["-o", str(out_file)])
                if delegation.output_schema is not None:
                    schema_file = work_tmp_dir / "output_schema.json"
                    schema_file.write_text(
                        json.dumps(delegation.output_schema, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    args.extend(["--output-schema", str(schema_file)])
            args.append("-")

        return AdapterPlan(
            program=self.binary,
            args=args,
            stdin_text=delegation.prompt,
            output_file=out_file,
            schema_file=schema_file,
            session_resumed=can_resume,
            downgraded_new_session=downgraded,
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

        # First event: thread.started -> extract thread_id immediately as session_id
        if ev_type == "thread.started":
            return ParsedEvent(
                event_type="thread.started",
                session_id=obj.get("thread_id"),
                progress_text="Codex thread started",
            )

        # Item completed (agent_message)
        if ev_type == "item.completed":
            item = obj.get("item") or {}
            if item.get("type") == "agent_message":
                text = item.get("text")
                if isinstance(text, str):
                    return ParsedEvent(
                        event_type="item.completed",
                        text_output=text,
                        progress_text=text[:200],
                    )
            return None

        # Turn completed -> accumulate token usage
        if ev_type == "turn.completed":
            usage_raw = obj.get("usage") or {}
            usage = UsageTelemetry(
                input_tokens=usage_raw.get("input_tokens"),
                output_tokens=usage_raw.get("output_tokens"),
                cost_usd=usage_raw.get("cost_usd"),
            )
            return ParsedEvent(
                event_type="turn.completed",
                usage=usage,
                is_final=True,
            )

        # Error event
        if ev_type in ("error", "turn.failed"):
            err_msg = obj.get("message") or (obj.get("error") or {}).get("message") or str(obj)
            return ParsedEvent(
                event_type=ev_type,
                error_text=str(err_msg),
                is_final=ev_type == "turn.failed",
            )

        # Forward compatibility: silently ignore unknown event types
        return None

    def finalize_output(
        self,
        plan: AdapterPlan,
        events: list[ParsedEvent],
    ) -> tuple[dict[str, Any] | None, str, UsageTelemetry | None]:
        # Aggregate token usage across all turn.completed events
        total_in = 0
        total_out = 0
        total_cost: float | None = None
        has_usage = False
        last_agent_msg = ""

        for ev in events:
            if ev.text_output:
                last_agent_msg = ev.text_output
            if ev.usage is not None:
                has_usage = True
                if ev.usage.input_tokens is not None:
                    total_in += ev.usage.input_tokens
                if ev.usage.output_tokens is not None:
                    total_out += ev.usage.output_tokens
                if ev.usage.cost_usd is not None:
                    total_cost = (total_cost or 0.0) + ev.usage.cost_usd

        # Prefer -o output file; fall back to last agent_message
        raw_text = last_agent_msg
        if plan.output_file is not None and plan.output_file.is_file():
            file_text = plan.output_file.read_text(encoding="utf-8", errors="replace").strip()
            if file_text:
                raw_text = file_text

        structured: dict[str, Any] | None = None
        if raw_text.strip().startswith("{"):
            try:
                maybe = json.loads(raw_text.strip())
                if isinstance(maybe, dict):
                    structured = maybe
            except json.JSONDecodeError:
                pass

        usage = (
            UsageTelemetry(input_tokens=total_in, output_tokens=total_out, cost_usd=total_cost)
            if has_usage
            else None
        )
        return structured, raw_text, usage
