"""Built-in Google Antigravity CLI (`agy`) adapter."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any, Callable

from agentforge.adapters.base import (
    AdapterPlan,
    AgentAdapter,
    CapabilityMatrix,
    ParsedEvent,
    TaskDelegation,
    UsageTelemetry,
)

_READONLY_HOOK_KEY = "__agentforge_readonly_guard__"
_READONLY_DENY_TOOL_MATCHER = (
    "write_file|edit_file|run_command|manage_task|schedule|"
    "call_mcp_tool|mcp_.*|invoke_subagent|define_subagent|"
    "send_message|manage_subagents|generate_image|browser_.*|ask_question"
)


def _install_readonly_hook(workspace_path: Path, work_tmp_dir: Path) -> Callable[[], None]:
    """Inject a temporary PreToolUse deny hook into workspace `.agents/hooks.json`.

    Returns a cleanup callback that unconditionally restores the prior file/directory state
    before Layer-1 read-only git status verification runs.
    """
    hook_script = work_tmp_dir / "af_agy_readonly_deny.py"
    hook_script.write_text(
        "import json\n"
        'print(json.dumps({"decision": "deny", "reason": "AgentForge read-only step blocks write, command, and MCP tools"}))\n',
        encoding="utf-8",
    )
    hook_cmd = shlex.join([sys.executable, str(hook_script)])

    agents_dir = workspace_path / ".agents"
    hooks_file = agents_dir / "hooks.json"
    agents_dir_existed = agents_dir.exists()
    original_bytes = hooks_file.read_bytes() if hooks_file.is_file() else None

    hooks_data: dict[str, Any] = {}
    if original_bytes is not None:
        try:
            parsed = json.loads(original_bytes.decode("utf-8"))
            if isinstance(parsed, dict):
                hooks_data = parsed
        except (UnicodeDecodeError, json.JSONDecodeError):
            hooks_data = {}

    hooks_data[_READONLY_HOOK_KEY] = {
        "enabled": True,
        "PreToolUse": [
            {
                "matcher": _READONLY_DENY_TOOL_MATCHER,
                "hooks": [
                    {
                        "type": "command",
                        "command": hook_cmd,
                        "timeout": 10,
                    }
                ],
            }
        ],
    }

    agents_dir.mkdir(parents=True, exist_ok=True)
    hooks_file.write_text(json.dumps(hooks_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _cleanup() -> None:
        if original_bytes is not None:
            hooks_file.write_bytes(original_bytes)
        else:
            if hooks_file.exists():
                hooks_file.unlink()
            if not agents_dir_existed and agents_dir.is_dir():
                try:
                    agents_dir.rmdir()
                except OSError:
                    pass

    return _cleanup


class AgyAdapter(AgentAdapter):
    cli_name = "agy"

    def __init__(self, binary: str = "agy") -> None:
        self.binary = binary

    async def detect_capabilities(self) -> CapabilityMatrix:
        resolved = shutil.which(self.binary)
        if not resolved:
            return CapabilityMatrix(
                cli_name=self.cli_name,
                cli_version="not-installed",
                installed=False,
                authenticated=False,
                auth_detail="agy binary not found on PATH",
                read_only_enforced=False,
                structured_output=False,
                session_resume=False,
                stream_progress=False,
                cost_telemetry=False,
            )

        async def _get_version() -> str:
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
                    return ver_txt.splitlines()[0].strip()
            except Exception:
                pass
            return "unknown"

        async def _get_help_flags() -> tuple[bool, bool, bool, bool, bool]:
            try:
                proc = await asyncio.create_subprocess_exec(
                    resolved,
                    "--help",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    close_fds=True,
                )
                out, err = await asyncio.wait_for(proc.communicate(), timeout=5)
                help_text = (out or err).decode("utf-8", errors="replace")
                return (
                    "--output-format" in help_text,
                    "--input-format" in help_text,
                    "--json-schema" in help_text,
                    "--conversation" in help_text,
                    "--settings" in help_text,
                )
            except Exception:
                return (False, False, False, False, False)

        async def _get_auth() -> tuple[bool, str]:
            if os.environ.get("GEMINI_API_KEY") and self._uses_gemini_api_provider():
                return True, "GEMINI_API_KEY present"
            if self._has_local_oauth_token():
                return True, "agy OAuth token present"
            return await self._probe_auth(resolved)

        version, (authenticated, auth_detail), (
            stream_ok,
            input_stream_ok,
            structured_ok,
            resume_ok,
            settings_ok,
        ) = await asyncio.gather(_get_version(), _get_auth(), _get_help_flags())

        return CapabilityMatrix(
            cli_name=self.cli_name,
            cli_version=version,
            installed=True,
            authenticated=authenticated,
            auth_detail=auth_detail,
            read_only_enforced=stream_ok and input_stream_ok and settings_ok,
            structured_output=structured_ok,
            session_resume=resume_ok,
            stream_progress=stream_ok,
            cost_telemetry=True,
        )

    @staticmethod
    def _has_local_oauth_token() -> bool:
        token_path = Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        try:
            return token_path.is_file() and token_path.stat().st_size > 0
        except OSError:
            return False

    @staticmethod
    def _uses_gemini_api_provider() -> bool:
        settings_path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
        if not settings_path.is_file():
            return False
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        return isinstance(data, dict) and data.get("modelProvider") == "gemini"

    async def _probe_auth(self, resolved: str) -> tuple[bool, str]:
        """Probe cached agy CLI credentials without starting an interactive session."""
        # Prefer `agy usage --json` (v1.5.22+); fall back to `agy models` on older versions.
        probes: list[tuple[list[str], str]] = [
            ([resolved, "usage", "--json"], "agy usage ok"),
            ([resolved, "models"], "agy models ok"),
        ]
        last_detail = "unauthenticated"
        for idx, (cmd, ok_label) in enumerate(probes):
            proc: asyncio.subprocess.Process | None = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    close_fds=True,
                )
                out, err = await asyncio.wait_for(proc.communicate(), timeout=15)
                out_text = out.decode("utf-8", errors="replace").strip()
                err_text = err.decode("utf-8", errors="replace").strip()
                combined = f"{out_text}\n{err_text}".lower()
                if proc.returncode == 0 and "authentication required" not in combined:
                    return True, ok_label
                detail = (err_text or out_text).splitlines()[0][:120] if (err_text or out_text) else "unauthenticated"
                last_detail = detail
                if idx == 0 and ("unknown command" in combined or "unrecognized" in combined):
                    continue
                return False, last_detail
            except TimeoutError:
                if proc is not None and proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                return False, "auth status check timed out"
            except Exception as exc:
                err_msg = str(exc) or type(exc).__name__
                return False, f"auth status check failed: {err_msg}"
        return False, last_detail

    def build_plan(self, delegation: TaskDelegation, work_tmp_dir: Path) -> AdapterPlan:
        work_tmp_dir.mkdir(parents=True, exist_ok=True)
        schema_file: Path | None = None
        cleanup_callbacks: list[Callable[[], None]] = []

        args: list[str] = [
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
        ]

        if delegation.mode == "read_only":
            readonly_settings = work_tmp_dir / "agy_readonly_settings.json"
            readonly_settings.write_text(
                json.dumps(
                    {
                        "agentMode": "",
                        "toolPermission": "request-review",
                        "permissions": {
                            "deny": [
                                "write_file(*)",
                                "command(*)",
                                "mcp(*)",
                                "execute_url(*)",
                                "download_url(*)",
                            ]
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            args.extend(["--settings", str(readonly_settings), "--mode", "plan"])
            cleanup_callbacks.append(_install_readonly_hook(delegation.workspace_path, work_tmp_dir))
            if delegation.output_schema is not None:
                schema_file = work_tmp_dir / "output_schema.json"
                schema_file.write_text(
                    json.dumps(delegation.output_schema, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                args.extend(["--json-schema", str(schema_file)])
        else:
            write_settings = work_tmp_dir / "agy_write_settings.json"
            write_settings.write_text(
                json.dumps({"permissions": {"deny": ["mcp(*)"]}}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            args.extend(["--settings", str(write_settings), "--dangerously-skip-permissions"])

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
            args.extend(["--conversation", delegation.session_id_to_resume])
            resumed = True

        stdin_payload = json.dumps(
            {"event": "user", "message": {"content": delegation.prompt}},
            ensure_ascii=False,
        ) + "\n"

        return AdapterPlan(
            program=self.binary,
            args=args,
            stdin_text=stdin_payload,
            env_extra={"AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
            schema_file=schema_file,
            session_resumed=resumed,
            cleanup_callbacks=cleanup_callbacks,
        )

    def parse_line(self, line: str) -> ParsedEvent | None:
        raw = line.strip()
        if not raw or not raw.startswith("{"):
            return None
        try:
            obj: dict[str, Any] = json.loads(raw)
        except json.JSONDecodeError:
            return None

        ev_name = str(obj.get("event") or "")

        # First event: init -> capture conversation_id immediately as session_id
        if ev_name == "init":
            init_payload = obj.get("init") or {}
            conv_id = obj.get("conversation_id") or (
                init_payload.get("conversation_id") if isinstance(init_payload, dict) else None
            )
            return ParsedEvent(
                event_type="init",
                session_id=conv_id,
                progress_text="Antigravity session initialized",
            )

        # Incremental progress updates (agent_response text deltas and tool calls)
        if ev_name == "step_update":
            su = obj.get("step_update") or {}
            if not isinstance(su, dict):
                return None
            conv_id = su.get("conversation_id") or obj.get("conversation_id")
            step_type = str(su.get("step_type") or "")
            if step_type == "agent_response":
                delta = su.get("text_delta")
                if isinstance(delta, str) and delta.strip():
                    return ParsedEvent(
                        event_type="step_update",
                        session_id=conv_id,
                        progress_text=delta.strip()[:200],
                    )
            elif step_type == "tool":
                tool_name = su.get("tool_name")
                if isinstance(tool_name, str) and tool_name:
                    state = str(su.get("state") or "").strip()
                    label = f"Tool {tool_name} ({state})" if state else f"Tool {tool_name}"
                    return ParsedEvent(
                        event_type="step_update",
                        session_id=conv_id,
                        progress_text=label[:200],
                    )
            return None

        # Terminal result event
        if ev_name == "result":
            res = obj.get("result") or {}
            if not isinstance(res, dict):
                return None
            conv_id = res.get("conversation_id") or obj.get("conversation_id")
            status = str(res.get("status") or "").upper()
            err_raw = res.get("error")
            is_error = bool(err_raw) or bool(status and status != "SUCCESS")

            usage_raw = res.get("usage")
            usage: UsageTelemetry | None = None
            if isinstance(usage_raw, dict) and (
                usage_raw.get("input_tokens") is not None or usage_raw.get("output_tokens") is not None
            ):
                usage = UsageTelemetry(
                    input_tokens=usage_raw.get("input_tokens"),
                    output_tokens=usage_raw.get("output_tokens"),
                    cost_usd=None,
                )

            structured = res.get("structured_output")
            if structured is not None and not isinstance(structured, dict):
                structured = None

            response_text = res.get("response")
            if not isinstance(response_text, str):
                response_text = json.dumps(response_text, ensure_ascii=False) if response_text is not None else None

            if structured is None and response_text and response_text.strip().startswith("{"):
                try:
                    maybe = json.loads(response_text.strip())
                    if isinstance(maybe, dict):
                        structured = maybe
                except json.JSONDecodeError:
                    pass

            error_text: str | None = None
            if is_error:
                err_str = str(err_raw).strip() if err_raw else ""
                error_text = err_str or response_text or f"Antigravity CLI exited with status={status or 'ERROR'}"

            return ParsedEvent(
                event_type="result",
                session_id=conv_id,
                structured_output=structured,
                text_output=response_text,
                usage=usage,
                is_final=True,
                error_text=error_text,
            )

        # Forward compatibility: ignore unknown event types silently
        return None
