"""Common InvocationRunner: process groups, chunked frame reader, guards, redaction, InvocationRecord."""

from __future__ import annotations

import asyncio
import tempfile
import time
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from typing import Callable

from agentforge.adapters.agy import AgyAdapter
from agentforge.adapters.base import (
    AdapterCapabilityError,
    AgentAdapter,
    CapabilityMatrix,
    ExitReason,
    InvocationRecord,
    InvocationResult,
    ParsedEvent,
    ReadOnlyCapabilityError,
    TaskDelegation,
)
from agentforge.adapters.claude_code import ClaudeCodeAdapter
from agentforge.adapters.codex import CodexAdapter
from agentforge.adapters.mcp_policy import claude_registry_event, verify_cli_registry
from agentforge.config.loader import load_global_agent_config, resolve_org_config_path
from agentforge.config.toolchains import active_versions, apply_tools
from agentforge.kernel import process
from agentforge.kernel.lock import (
    RunLock,
    get_process_start_time,
    terminate_pgid_and_verify,
)
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.store import ActivePgidEntry, EventLog, StateStore, new_id, utc_now_iso
from agentforge.mcp_runtime.bridge import AgentToolScope, open_bridge
from agentforge.mcp_runtime.secrets import SecretBroker


def _agent_command(argv: list[str], env: dict[str, str], cwd: Path) -> list[str]:
    """Pin the CLI executable and its Node interpreter before selecting project tools."""
    command = process.resolve_argv(argv, env=env, cwd=cwd)
    if "node" in active_versions():
        with Path(command[0]).open("rb") as handle:
            shebang = handle.readline(256).strip()
        if shebang in {b"#!/usr/bin/env node", b"#!/usr/bin/env -S node"}:
            command = process.resolve_argv(["node", *command], env=env, cwd=cwd)
    apply_tools(env)
    return command


def get_adapter(name: str) -> AgentAdapter:
    if name == "claude-code":
        return ClaudeCodeAdapter()
    if name == "codex":
        return CodexAdapter()
    if name == "agy":
        return AgyAdapter()
    raise ValueError(f"Unsupported agent adapter: {name}")


async def read_stream_chunked_lines(
    stream: asyncio.StreamReader,
    on_line: Callable[[str], None],
    chunk_size: int = 65536,
) -> None:
    """Read an asyncio StreamReader in 64KB chunks and split manually on '\\n'."""
    buf = bytearray()
    while True:
        chunk = await stream.read(chunk_size)
        if not chunk:
            break
        buf.extend(chunk)
        while True:
            nl_idx = buf.find(b"\n")
            if nl_idx == -1:
                break
            raw_line = bytes(buf[:nl_idx])
            del buf[: nl_idx + 1]
            on_line(raw_line.decode("utf-8", errors="replace"))
    if buf:
        on_line(bytes(buf).decode("utf-8", errors="replace"))


class InvocationRunner:
    """Executes an AgentAdapter plan with process group isolation, capability guards, streaming, and telemetry."""

    def __init__(
        self,
        store: StateStore,
        state_root: Path,
        run_slug: str,
        event_log: EventLog | None = None,
        run_lock: RunLock | None = None,
        *,
        env_overrides: dict[str, str] | None = None,
    ) -> None:
        self.store = store
        self.state_root = state_root
        self.run_slug = run_slug
        self.event_log = event_log
        self.run_lock = run_lock
        self.env_overrides = env_overrides or {}
        self._caps_cache: dict[str, CapabilityMatrix] = {}

    async def get_capabilities(self, adapter: AgentAdapter) -> CapabilityMatrix:
        if adapter.cli_name not in self._caps_cache:
            self._caps_cache[adapter.cli_name] = await adapter.detect_capabilities()
        return self._caps_cache[adapter.cli_name]

    async def invoke(
        self,
        adapter: AgentAdapter,
        delegation: TaskDelegation,
        on_session_id: Callable[[str], None] | None = None,
    ) -> InvocationResult:
        caps = await self.get_capabilities(adapter)

        if not caps.installed:
            raise AdapterCapabilityError(f"Cannot start '{adapter.cli_name}'. {caps.auth_detail}")

        if caps.sandbox_error:
            raise ReadOnlyCapabilityError(caps.sandbox_error)

        # Guard 1: Read-only CLI enforcement
        if delegation.mode == "read_only" and not caps.read_only_enforced:
            raise ReadOnlyCapabilityError(
                f"Adapter '{adapter.cli_name}' (version {caps.cli_version}) cannot enforce read-only mode "
                f"(installed={caps.installed}, read_only_enforced={caps.read_only_enforced}). "
                "Blocking step instead of silently downgrading to read-write."
            )

        providers = load_global_agent_config().mcps
        for binding in delegation.allowed_mcps:
            if providers.get(binding.resource.provider_id) != binding.provider:
                raise AdapterCapabilityError("Organization MCP policy changed. Reload the run.")
            if any(
                binding.provider.operations[name].kind == "mutation"
                or (delegation.mode == "read_only" and binding.provider.operations[name].kind != "read")
                for name in binding.allowed_tools
            ):
                raise ReadOnlyCapabilityError("Invocation requested an external operation outside its mode")

        # Guard 3: Model selection capability check
        if delegation.model is not None and not caps.model_selection:
            raise AdapterCapabilityError(
                f"Adapter '{adapter.cli_name}' (version {caps.cli_version}) does not support explicit "
                f"model selection ('{delegation.model}') for role '{delegation.role_name}'."
            )

        # Guard 4: Reasoning effort capability check
        if delegation.reasoning_effort is not None and not caps.reasoning_effort:
            raise AdapterCapabilityError(
                f"Adapter '{adapter.cli_name}' (version {caps.cli_version}) does not support "
                f"reasoning_effort='{delegation.reasoning_effort}' for role '{delegation.role_name}'."
            )

        # Guard 5: Scoped MCP isolation capability check
        governed = bool(delegation.mcp_governed or delegation.allowed_mcps)
        if governed and not caps.mcp_scoping:
            mcp_names = ", ".join(m.name for m in delegation.allowed_mcps)
            raise AdapterCapabilityError(
                f"Adapter '{adapter.cli_name}' (version {caps.cli_version}) does not support isolated "
                f"per-invocation MCP scoping for server(s): {mcp_names}."
            )

        inv_id = new_id("inv")
        logs_dir = self.state_root / "runs" / self.run_slug / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        raw_log_abs = logs_dir / f"{inv_id}.log"
        raw_log_rel = f"runs/{self.run_slug}/logs/{inv_id}.log"

        start_ts = time.monotonic()
        events: list[ParsedEvent] = []
        stderr_lines: list[str] = []
        captured_session_id: str | None = delegation.session_id_to_resume
        session_persisted = False
        mcps_used = [m.name for m in delegation.allowed_mcps]

        org_path = resolve_org_config_path()
        scope = AgentToolScope(delegation.allowed_mcps, cwd=org_path.parent if org_path else None)
        async with AsyncExitStack() as stack:
            tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=f"af_inv_{inv_id}_")))
            endpoints, bridge_env = await stack.enter_async_context(open_bridge(scope))
            isolated_profile = governed and adapter.cli_name in {"codex", "agy"}
            scoped_delegation = replace(
                delegation, mcp_endpoints=endpoints,
                session_id_to_resume=None if isolated_profile else delegation.session_id_to_resume,
            )
            plan = adapter.build_plan(scoped_delegation, tmp_dir)
            if isolated_profile and delegation.session_id_to_resume:
                plan.downgraded_new_session = True
                captured_session_id = None
            stack.callback(adapter.cleanup_plan, plan)

            if self.event_log:
                self.event_log.append(
                    "invocation.started",
                    payload={
                        "invocation_id": inv_id,
                        "role_name": delegation.role_name,
                        "prompt_id": delegation.prompt_id,
                        "attempt": delegation.attempt,
                        "trigger_reason": delegation.trigger_reason,
                        "cli_name": adapter.cli_name,
                        "model": delegation.model,
                        "reasoning_effort": delegation.reasoning_effort,
                        "skills_used": list(delegation.skills_used),
                        "mcps_used": mcps_used,
                        "mode": delegation.mode,
                        "session_resumed": plan.session_resumed,
                        "downgraded_new_session": plan.downgraded_new_session,
                    },
                    step_key=delegation.step_key,
                )

            broker = SecretBroker(providers)
            env = broker.build_agent_env(
                adapter.cli_name, delegation.agent_env_allowlist, {**plan.env_extra, **self.env_overrides}
            )
            redactor = broker.redactor()
            env.update(bridge_env)
            if governed:
                await verify_cli_registry(
                    adapter.cli_name, plan, endpoints, env, tmp_dir / "cli-home", delegation.workspace_path,
                )

            launch_argv = _agent_command(
                [plan.program, *plan.args], env=env, cwd=delegation.workspace_path
            )
            if adapter.cli_name in {"claude-code", "agy"}:
                from agentforge.kernel.sandbox import (
                    build_agent_sandbox_spec,
                    resolve_sandbox_backend,
                )

                backend = resolve_sandbox_backend()
                ro_paths = [
                    *delegation.read_only_dirs,
                    *(img.resolve().parent for img in delegation.image_paths),
                ]
                spec = build_agent_sandbox_spec(
                    adapter.cli_name,
                    delegation.workspace_path,
                    read_only=(delegation.mode == "read_only"),
                    tmp_dir=tmp_dir,
                    readonly_paths=ro_paths,
                )
                launch_argv = backend.wrap_command(launch_argv, spec)

            proc = await process.spawn(
                *launch_argv,
                cwd=str(delegation.workspace_path),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                close_fds=True,
            )

            pgid = proc.pid
            proc_start_time = get_process_start_time(proc.pid) or f"pid:{proc.pid}:{utc_now_iso()}"
            if self.run_lock is not None:
                self.run_lock.register_pgid(
                    ActivePgidEntry(
                        pgid=pgid,
                        pid=proc.pid,
                        start_time=proc_start_time,
                        worktree_path=str(delegation.workspace_path),
                    )
                )

            if proc.stdin is not None:
                try:
                    proc.stdin.write(plan.stdin_text.encode("utf-8"))
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    proc.stdin.close()

            log_fp = raw_log_abs.open("w", encoding="utf-8")
            cancel_triggered = False
            timeout_triggered = False
            cleanup_confirmed = True
            remaining_dir_pids: list[int] = []

            require_claude_init = governed and isinstance(adapter, ClaudeCodeAdapter)
            claude_verified = not require_claude_init

            def _handle_stdout_line(line: str) -> None:
                nonlocal captured_session_id, session_persisted, claude_verified
                if require_claude_init:
                    verified = claude_registry_event(line, endpoints)
                    if verified is False:
                        claude_verified = False
                        process.signal_group(pgid, force=True)
                        return
                    if verified:
                        claude_verified = True
                    if not claude_verified:
                        return
                redacted = redactor.redact_text(line)
                log_fp.write(redacted + "\n")
                log_fp.flush()
                ev = adapter.parse_line(redacted)
                if ev is not None:
                    events.append(ev)
                    if ev.session_id and not session_persisted:
                        captured_session_id = ev.session_id
                        session_persisted = True
                        if on_session_id is not None:
                            on_session_id(ev.session_id)
                        if self.event_log:
                            self.event_log.append(
                                "invocation.session_captured",
                                payload={"invocation_id": inv_id, "session_id": ev.session_id},
                                step_key=delegation.step_key,
                            )
                    elif ev.progress_text and self.event_log:
                        self.event_log.append(
                            "invocation.progress",
                            payload={"invocation_id": inv_id, "text": ev.progress_text[:300]},
                            step_key=delegation.step_key,
                        )

            def _handle_stderr_line(line: str) -> None:
                redacted = redactor.redact_text(line)
                stderr_lines.append(redacted)
                log_fp.write(f"[stderr] {redacted}\n")
                log_fp.flush()

            async def _watch_cancel_and_timeout() -> None:
                nonlocal cancel_triggered, timeout_triggered, cleanup_confirmed, remaining_dir_pids
                deadline = start_ts + delegation.timeout_sec
                while proc.returncode is None:
                    await asyncio.sleep(0.5)
                    if proc.returncode is not None:
                        break
                    run = self.store.get_run(delegation.run_id)
                    if run is not None and run.cancel_requested_at is not None:
                        cancel_triggered = True
                        break
                    if time.monotonic() >= deadline:
                        timeout_triggered = True
                        break

                if cancel_triggered or timeout_triggered:
                    term = await terminate_pgid_and_verify(
                        pgid=pgid,
                        worktree_path=delegation.workspace_path,
                    )
                    cleanup_confirmed = term.fully_clean
                    remaining_dir_pids = term.remaining_dir_pids

            watcher = asyncio.create_task(_watch_cancel_and_timeout())
            try:
                assert proc.stdout is not None and proc.stderr is not None
                await asyncio.gather(
                    read_stream_chunked_lines(proc.stdout, _handle_stdout_line),
                    read_stream_chunked_lines(proc.stderr, _handle_stderr_line),
                    proc.wait(),
                )
            finally:
                watcher.cancel()
                try:
                    await watcher
                except asyncio.CancelledError:
                    pass
                if proc.returncode is None or process.group_alive(pgid):
                    term = await terminate_pgid_and_verify(pgid, delegation.workspace_path)
                    cleanup_confirmed = term.fully_clean
                    remaining_dir_pids = term.remaining_dir_pids
                process.release(pgid)
                log_fp.close()

                if self.run_lock is not None and cleanup_confirmed:
                    self.run_lock.unregister_pgid(pgid)

            duration_ms = int((time.monotonic() - start_ts) * 1000)
            exit_code = proc.returncode

            has_final_error = any(e.is_final and e.error_text for e in events)
            if cancel_triggered:
                exit_reason = ExitReason.CANCELED
            elif timeout_triggered:
                exit_reason = ExitReason.TIMEOUT
            elif exit_code == 0 and not has_final_error and claude_verified:
                exit_reason = ExitReason.SUCCEEDED
            else:
                exit_reason = ExitReason.FAILED

            structured_out, text_out, usage = adapter.finalize_output(plan, events)

            error_summary: str | None = None
            if exit_reason != ExitReason.SUCCEEDED:
                err_events = [e.error_text for e in events if e.error_text]
                if not claude_verified:
                    error_summary = "Claude Code did not confirm the authorized MCP server registry."
                elif err_events:
                    error_summary = redact_text(err_events[-1])[:1000]
                elif stderr_lines:
                    error_summary = redact_text("\n".join(stderr_lines[-10:]))[:1000]
                else:
                    error_summary = f"Invocation ended with {exit_reason.value} (exit_code={exit_code})"

            record = InvocationRecord(
                invocation_id=inv_id,
                run_id=delegation.run_id,
                cycle=delegation.cycle,
                step_key=delegation.step_key,
                task_id=delegation.task_id,
                role_name=delegation.role_name,
                prompt_id=delegation.prompt_id,
                attempt=delegation.attempt,
                trigger_reason=delegation.trigger_reason,
                cli_name=adapter.cli_name,
                cli_version=caps.cli_version,
                model=delegation.model,
                reasoning_effort=delegation.reasoning_effort,
                skills_used=list(delegation.skills_used),
                mcps_used=mcps_used,
                mode=delegation.mode,
                workspace_commit_sha=delegation.workspace_commit_sha,
                session_id=captured_session_id,
                session_resumed=plan.session_resumed,
                exit_reason=exit_reason,
                exit_code=exit_code,
                artifact_paths=[],
                duration_ms=duration_ms,
                usage=usage,
                raw_log_path=raw_log_rel,
                error_summary=error_summary,
            )

            self.store.record_invocation(record.model_dump(mode="json"))
            if self.event_log:
                self.event_log.append(
                    "invocation.finished",
                    payload={
                        "invocation_id": inv_id,
                        "role_name": delegation.role_name,
                        "prompt_id": delegation.prompt_id,
                        "attempt": delegation.attempt,
                        "trigger_reason": delegation.trigger_reason,
                        "cli_name": adapter.cli_name,
                        "model": delegation.model,
                        "reasoning_effort": delegation.reasoning_effort,
                        "skills_used": list(delegation.skills_used),
                        "mcps_used": mcps_used,
                        "exit_reason": exit_reason.value,
                        "exit_code": exit_code,
                        "duration_ms": duration_ms,
                        "cleanup_confirmed": cleanup_confirmed,
                    },
                    step_key=delegation.step_key,
                )

            return InvocationResult(
                record=record,
                structured_output=structured_out,
                text_output=text_out,
                cleanup_confirmed=cleanup_confirmed,
                remaining_dir_pids=remaining_dir_pids,
                external_references=list(scope.references.values()),
            )
