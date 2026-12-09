"""Built-in Claude Code CLI adapter (TD §3.4)."""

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

        # Check CLI help for read-only flags support
        read_only_ok = False
        structured_ok = False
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

        if delegation.mode == "read_only":
            allowed = "Read,Glob,Grep"
            if delegation.output_schema is not None:
                # Allow internal StructuredOutput tool when --json-schema is active
                allowed = "Read,Glob,Grep,StructuredOutput"
            args.extend(
                [
                    "--allowedTools",
                    allowed,
                    "--disallowedTools",
                    "Edit,Write,NotebookEdit,Bash,mcp__*",
                ]
            )
            if delegation.output_schema is not None:
                args.extend(["--json-schema", json.dumps(delegation.output_schema, ensure_ascii=False)])
        else:
            args.extend(
                [
                    "--allowedTools",
                    "Read,Glob,Grep,Edit,Write,NotebookEdit,Bash",
                    "--disallowedTools",
                    "mcp__*",
                ]
            )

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

        # First event: system/init -> extract session_id immediately
        if ev_type == "system" and subtype == "init":
            return ParsedEvent(
                event_type="system.init",
                session_id=obj.get("session_id"),
                progress_text="Session initialized",
            )

        # Assistant / tool progress events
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

        # Final result event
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

            # If structured_output wasn't populated separately but result is JSON object string, try parsing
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

        # Forward compatibility: ignore unknown event types silently without raising!
        return None
