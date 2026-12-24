"""Local E2E test runner with 8-state lifecycle, worktree isolation, and dev server management."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentforge.contracts.external import ExternalDriftEvidence
from agentforge.e2e._dynamic_port import PortLease, expand, lease_port, runtime_identity
from agentforge.e2e._runner_env import (
    E2eRunConfig,
    E2eRunLease,
    _ActiveProcess,
    _build_child_env,
    _build_dev_server_env,
    _collect_secret_values,
    _ManagedDevServer,
    redact_secrets,
)
from agentforge.e2e._runner_helpers import (
    _build_summary_from_report,
    _remove_pid_file,
    _validate_report_identity,
    _write_pid_file,
    cleanup_e2e_artifacts,
    recover_stale_e2e_runs,
)
from agentforge.e2e.installation import resolve_runner
from agentforge.e2e.models import (
    E2eAcceptanceManifestV1,
    E2eCounts,
    E2eReportSummaryV1,
    E2eRunSummary,
)
from agentforge.kernel import process
from agentforge.kernel.command_runner import run_command
from agentforge.kernel.filesystem import atomic_text
from agentforge.kernel.lock import (
    TerminationResult,
    find_processes_using_dir,
    get_process_start_time,
    is_pgid_alive,
    terminate_pgid_and_verify,
)
from agentforge.kernel.storage import require_storage
from agentforge.requirements.store import RequirementStore

__all__ = [
    "E2eRunConfig",
    "E2eRunLease",
    "E2eRunner",
    "_ManagedDevServer",
    "_build_child_env",
    "_build_dev_server_env",
    "_validate_report_identity",
    "cleanup_e2e_artifacts",
    "recover_stale_e2e_runs",
    "redact_secrets",
]

async def _terminate_and_reap(
    proc: asyncio.subprocess.Process | None,
    pgid: int | None,
    worktree_path: Path,
) -> TerminationResult | None:
    term_res: TerminationResult | None = None
    if pgid is not None and proc is not None and proc.returncode is None:
        term_res = await terminate_pgid_and_verify(pgid, worktree_path)
    elif pgid is not None and is_pgid_alive(pgid):
        term_res = TerminationResult(pgid_exited=False, remaining_dir_pids=[])
    if proc is not None and proc.returncode is None:
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except (TimeoutError, ProcessLookupError):
            pass
    return term_res


class E2eRunner:
    """Drives local `af-e2e run` subprocesses under process-group isolation and SQLite state tracking."""

    def __init__(self, store: RequirementStore) -> None:
        self.store = store
        self._active: dict[tuple[str, str], _ActiveProcess] = {}

    async def execute(
        self, config: E2eRunConfig, *, check_environment: Callable[[], Awaitable[list[ExternalDriftEvidence]]] | None = None,
    ) -> E2eRunSummary:
        from agentforge.kernel.concurrency import get_resource_limiter

        config.output_dir.mkdir(parents=True, exist_ok=True)
        wt_hash = hashlib.sha256(str(config.worktree_path.resolve()).encode("utf-8")).hexdigest()[:16]
        worktree_lease = E2eRunLease(self.store.root / "e2e_locks" / f"wt_{wt_hash}.lock")
        run_lease = E2eRunLease(config.output_dir / "runner.lock")

        worktree_lease.acquire()
        try:
            run_lease.acquire()
        except Exception:
            worktree_lease.release()
            raise

        try:
            async with get_resource_limiter().e2e_slot():
                if config.resolved_frontend_service_mode() == "managed" and config.managed_port_mode == "auto":
                    with lease_port(self.store.root / "e2e_locks" / "ports", config.requirement_id, config.e2e_run_id) as lease:
                        try:
                            expanded = expand(config, lease.port)
                        except Exception:
                            lease.confirm_clean()  # No process was started.
                            raise
                        return await self._execute_locked(expanded, check_environment=check_environment, port_lease=lease)
                return await self._execute_locked(config, check_environment=check_environment)
        finally:
            run_lease.release()
            worktree_lease.release()

    async def _execute_locked(
        self, config: E2eRunConfig, *, check_environment: Callable[[], Awaitable[list[ExternalDriftEvidence]]] | None = None,
        port_lease: PortLease | None = None,
    ) -> E2eRunSummary:
        started_at = datetime.now(timezone.utc)
        secrets = _collect_secret_values({**config.env_overrides, **config.dev_server_env})
        cache_dir = config.cache_dir or (config.output_dir / "cache")
        cache_dir.mkdir(parents=True, exist_ok=True)

        pid_payload: dict[str, Any] = {
            "requirement_id": config.requirement_id,
            "e2e_run_id": config.e2e_run_id,
            "worktree_path": str(config.worktree_path),
            "dev_server_managed": False,
            "base_url": config.base_url,
            "runtime_id": runtime_identity(),
            **(port_lease.identity if port_lease else {}),
        }

        def _on_dev_server_started(dev_pid: int, dev_pgid: int) -> None:
            pid_payload["dev_spawn_pending"] = False
            pid_payload["dev_server_managed"] = True
            pid_payload["dev_server_pid"] = dev_pid
            pid_payload["dev_server_start"] = get_process_start_time(dev_pid)
            pid_payload["dev_server_pgid"] = dev_pgid
            _write_pid_file(config.output_dir, pid_payload)

        dev_server = _ManagedDevServer(config, secrets=secrets, on_started=_on_dev_server_started)
        key = (config.requirement_id, config.e2e_run_id)
        proc: asyncio.subprocess.Process | None = None
        pgid: int | None = None
        term_res: TerminationResult | None = None
        running: E2eRunSummary | None = None
        cleanup_pending: bool | None = None

        async def cleanup() -> bool:
            nonlocal cleanup_pending
            if cleanup_pending is not None:
                return cleanup_pending
            self._active.pop(key, None)
            dev_reaped, dev_term_res = await asyncio.shield(dev_server.stop())
            proc_reaped = proc is None or proc.returncode is not None
            pgid_clean, dev_pgid_clean = (term_res is None or term_res.fully_clean), (dev_term_res is None or dev_term_res.fully_clean)
            if port_lease:
                # Recheck workspace after both known process groups stop.
                pgid_clean = (pgid is None or not is_pgid_alive(pgid)) and not pid_payload.get("runner_spawn_pending")
                dev_pgid_clean = (dev_term_res is None or dev_term_res.pgid_exited)
                process_clean = proc_reaped and pgid_clean and dev_reaped and dev_pgid_clean and not find_processes_using_dir(config.worktree_path)
                clean = process_clean and port_lease.confirm_clean()
            else:
                clean = proc_reaped and pgid_clean and dev_reaped and dev_pgid_clean
            if proc is not None:
                process.release(proc.pid)
            cleanup_pending = not clean
            if clean:
                _remove_pid_file(config.output_dir)
            else:
                pid_payload["cleanup_pending"] = True
                _write_pid_file(config.output_dir, pid_payload)
            return cleanup_pending

        async def finish(summary: E2eRunSummary, *, detail=None) -> E2eRunSummary:
            pending = await cleanup()
            updates = {"cleanup_pending": pending}
            if port_lease:
                updates.update(managed_port=port_lease.port, managed_service_runtime_id=pid_payload["runtime_id"])
                if dev_server.ready_listener:
                    updates.update(managed_service_pid=dev_server.ready_listener[0], managed_service_start=dev_server.ready_listener[1])
            if pending and (port_lease or summary.status == "passed"):
                updates.update(status="error", execution_complete=False, required_all_passed=False,
                               error_message=(summary.error_message + "; " if summary.error_message else "") + "Cleanup pending: process or port release unconfirmed.")
            return self.store.update_e2e_run_state(summary.model_copy(update=updates), detail=detail)

        try:
            queued = E2eRunSummary(
                e2e_run_id=config.e2e_run_id,
                sequence=1,
                requirement_id=config.requirement_id,
                repo_id=config.repo_id,
                purpose=config.purpose,
                origin="local_run",
                scope=config.scope,
                base_url=config.base_url,
                status="queued",
                counts=E2eCounts(),
                snapshot=config.snapshot,
                environment_confirmed=config.environment_confirmed,
                execution_complete=False,
                parent_run_id=config.parent_run_id,
                report_dir=str(config.output_dir),
                started_at=started_at,
                finished_at=None,
            )
            existing_queued: E2eRunSummary | None = None
            try:
                existing_summary, _ = self.store.get_e2e_run(
                    config.requirement_id, config.e2e_run_id
                )
                if existing_summary.status == "queued":
                    existing_queued = existing_summary
            except KeyError:
                existing_queued = None

            if existing_queued is not None:
                saved_queued = existing_queued
                seq = saved_queued.sequence
            else:
                saved_queued = self.store.create_e2e_run(queued)
                seq = saved_queued.sequence

            running = saved_queued.model_copy(update={"status": "running", "base_url": config.base_url})
            self.store.update_e2e_run_state(running)
            if port_lease:
                _write_pid_file(config.output_dir, pid_payload)

            require_storage(config.output_dir)
            require_storage(config.worktree_path)
            if (config.worktree_path / "package-lock.json").is_file():
                install = await run_command(
                    ["npm", "ci", "--no-audit", "--no-fund"], cwd=config.worktree_path,
                    timeout_sec=int(config.timeout_sec), sandbox_network="host",
                )
                atomic_text(config.output_dir / "npm-install.log", install.stdout + "\n" + install.stderr)
                if install.exit_code:
                    raise RuntimeError("npm ci failed in the accepted worktree. See npm-install.log.")
            if port_lease:
                pid_payload["dev_spawn_pending"] = True
                _write_pid_file(config.output_dir, pid_payload)
            await dev_server.ensure_ready()
            if port_lease:
                pid_payload["dev_spawn_pending"] = False
                assert dev_server.ready_listener is not None
                pid_payload["listener_pid"], pid_payload["listener_start"] = dev_server.ready_listener
                _write_pid_file(config.output_dir, pid_payload)

            runner_argv, expected_versions = resolve_runner()
            manifest_path: Path | None = None
            if config.snapshot is not None and config.required_case_ids:
                manifest = E2eAcceptanceManifestV1(
                    requirement_id=config.requirement_id,
                    repo_id=config.repo_id,
                    snapshot=config.snapshot,
                    required_case_ids=config.required_case_ids,
                    expected_versions=expected_versions,
                )
                manifest_path = config.output_dir / "manifest.json"
                atomic_text(manifest_path, manifest.model_dump_json(indent=2, exclude_none=True))

            cmd = [
                *runner_argv,
                "--requirement",
                config.requirement_id,
                "--scope",
                config.scope,
                "--output-dir",
                str(config.output_dir),
                "--cache-dir",
                str(cache_dir),
            ]
            if manifest_path is not None:
                cmd.extend(["--manifest", str(manifest_path)])
            nodes_module = config.nodes_module
            if not nodes_module:
                default_nodes = config.worktree_path / "e2e" / "nodes" / "index.mjs"
                if default_nodes.is_file():
                    nodes_module = str(default_nodes)
            if nodes_module:
                cmd.extend(["--nodes-module", nodes_module])
            for cid in config.case_ids:
                cmd.extend(["--case-id", cid])
            for tag in config.tags:
                cmd.extend(["--tag", tag])
            if config.grep:
                cmd.extend(["--grep", config.grep])

            env = _build_child_env(config, cache_dir)
            if port_lease:
                pid_payload["runner_spawn_pending"] = True
                _write_pid_file(config.output_dir, pid_payload)
            proc = await process.spawn(
                *cmd,
                cwd=str(config.worktree_path),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                )
            pgid = proc.pid
            active = _ActiveProcess(
                requirement_id=config.requirement_id,
                e2e_run_id=config.e2e_run_id,
                pgid=pgid,
                worktree_path=config.worktree_path,
            )
            self._active[key] = active
            pid_payload["runner_spawn_pending"] = False
            pid_payload["pid"] = proc.pid
            pid_payload["start"] = get_process_start_time(proc.pid)
            pid_payload["pgid"] = pgid
            _write_pid_file(config.output_dir, pid_payload)

            comm_task = asyncio.create_task(proc.communicate())
            cancel_task = asyncio.create_task(active.cancel_event.wait())
            done, _ = await asyncio.wait(
                {comm_task, cancel_task},
                timeout=config.timeout_sec,
                return_when=asyncio.FIRST_COMPLETED,
            )

            if active.canceled:
                if not comm_task.done():
                    comm_task.cancel()
                    try:
                        await comm_task
                    except (asyncio.CancelledError, ProcessLookupError):
                        pass
                cancel_task.cancel()
                term_res = await _terminate_and_reap(proc, pgid, config.worktree_path)
                finished_at = max(datetime.now(timezone.utc), started_at)
                canceled_summary = running.model_copy(
                    update={
                        "status": "canceled",
                        "execution_complete": False,
                        "finished_at": finished_at,
                        "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
                    }
                )
                return await finish(canceled_summary)

            if comm_task not in done:
                cancel_task.cancel()
                comm_task.cancel()
                try:
                    await comm_task
                except (asyncio.CancelledError, ProcessLookupError):
                    pass
                term_res = await _terminate_and_reap(proc, pgid, config.worktree_path)
                finished_at = max(datetime.now(timezone.utc), started_at)
                timed_out_summary = running.model_copy(
                    update={
                        "status": "timed_out",
                        "execution_complete": False,
                        "error_message": f"E2E runner timed out after {config.timeout_sec}s.",
                        "finished_at": finished_at,
                        "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
                    }
                )
                return await finish(timed_out_summary)

            cancel_task.cancel()
            _, stderr_bytes = comm_task.result()
            stderr_text = redact_secrets(
                stderr_bytes.decode("utf-8", errors="replace").strip(), secrets
            )

            summary_path = config.output_dir / "summary.json"
            if proc.returncode not in (0, 1):
                finished_at = max(datetime.now(timezone.utc), started_at)
                err_summary = running.model_copy(
                    update={
                        "status": "error",
                        "execution_complete": False,
                        "error_message": (
                            stderr_text[:500]
                            if stderr_text
                            else f"Runner exited with unexpected code {proc.returncode}"
                        ),
                        "finished_at": finished_at,
                        "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
                    }
                )
                return await finish(err_summary)

            if summary_path.is_file():
                report = E2eReportSummaryV1.model_validate_json(
                    summary_path.read_text(encoding="utf-8")
                )
                identity_err = _validate_report_identity(config, report, proc.returncode)
                if not await asyncio.to_thread(dev_server.listener_owned):
                    identity_err = "Managed E2E listener ownership was lost before acceptance."
                if not identity_err and expected_versions is not None:
                    actual = report.runtime_versions
                    if actual is None or (actual.runner, actual.playwright) != (
                        expected_versions.runner, expected_versions.playwright
                    ):
                        identity_err = "Report runtime versions do not match the installed Runner."
                    elif config.purpose == "acceptance" and report.browser_launched and (
                        actual.browser, actual.browser_revision
                    ) != (expected_versions.browser, expected_versions.browser_revision):
                        identity_err = "Report Chromium revision does not match the installed Runner."
                if identity_err is not None:
                    finished_at = max(datetime.now(timezone.utc), started_at)
                    mismatch_summary = running.model_copy(
                        update={
                            "status": "error",
                            "execution_complete": False,
                            "error_message": redact_secrets(identity_err, secrets)[:500],
                            "finished_at": finished_at,
                            "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
                        }
                    )
                    return await finish(mismatch_summary)

                final_summary, detail = _build_summary_from_report(
                    config, sequence=seq, report=report
                )
                if check_environment is not None and (drift := await check_environment()):
                    final_summary = final_summary.model_copy(update={
                        "status": "error", "external_drift": drift, "environment_confirmed": False,
                        "required_all_passed": False, "error_message": "External evidence became stale during E2E",
                    })
                if not await asyncio.to_thread(dev_server.listener_owned):
                    final_summary = final_summary.model_copy(update={
                        "status": "error", "execution_complete": False, "required_all_passed": False,
                        "error_message": "Managed E2E listener ownership was lost before acceptance.",
                    })
                return await finish(final_summary, detail=detail)

            finished_at = max(datetime.now(timezone.utc), started_at)
            err_summary = running.model_copy(
                update={
                    "status": "error",
                    "execution_complete": False,
                    "error_message": (
                        stderr_text[:500]
                        if stderr_text
                        else f"Runner exited with code {proc.returncode} without summary.json"
                    ),
                    "finished_at": finished_at,
                    "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
                }
            )
            return await finish(err_summary)
        except asyncio.CancelledError:
            term_res = await asyncio.shield(_terminate_and_reap(proc, pgid, config.worktree_path))
            if running is not None:
                finished_at = max(datetime.now(timezone.utc), started_at)
                try:
                    await finish(
                        running.model_copy(
                            update={
                                "status": "canceled",
                                "execution_complete": False,
                                "error_message": "Runner task was canceled.",
                                "finished_at": finished_at,
                            }
                        )
                    )
                except (KeyError, ValueError):
                    pass
            raise
        except Exception as exc:
            term_res = await _terminate_and_reap(proc, pgid, config.worktree_path)
            if running is not None:
                finished_at = max(datetime.now(timezone.utc), started_at)
                try:
                    await finish(
                        running.model_copy(
                            update={
                                "status": "error",
                                "execution_complete": False,
                                "error_message": redact_secrets(str(exc), secrets)[:500],
                                "finished_at": finished_at,
                            }
                        )
                    )
                except (KeyError, ValueError):
                    pass
            raise
        finally:
            await cleanup()

    async def cancel(self, requirement_id: str, e2e_run_id: str) -> bool:
        """Request cooperative/process-group cancellation for an active run."""
        active = self._active.get((requirement_id, e2e_run_id))
        if active is None:
            return False
        active.canceled = True
        active.cancel_event.set()
        return True
