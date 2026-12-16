"""E2E Runner lifecycle, process-group termination, worktree isolation, and lease-safe recovery (TD-AF-003 Batch 2C)."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

from agentforge.e2e.acceptance import is_report_execution_complete
from agentforge.e2e.models import (
    E2eAcceptanceManifestV1,
    E2eAcceptanceSnapshot,
    E2eCounts,
    E2eReportSummaryV1,
    E2eRunDetail,
    E2eRunStatus,
    E2eRunSummary,
)
from agentforge.kernel.lock import RunLockBusyError, is_pgid_alive, terminate_pgid_and_verify
from agentforge.kernel.store import new_id

if TYPE_CHECKING:
    from agentforge.requirements.store import RequirementStore


class E2eRunConfig(BaseModel):
    """Execution configuration for a single E2E runner invocation."""

    requirement_id: str = Field(min_length=1)
    e2e_run_id: str = Field(default_factory=lambda: new_id("e2e"))
    repo_id: str = Field(min_length=1)
    repo_path: Path
    worktree_path: Path
    output_dir: Path
    purpose: Literal["acceptance", "diagnostic"] = "acceptance"
    scope: Literal["req", "p0", "all"] = "req"
    base_url: str = Field(min_length=1)
    environment_confirmed: bool = False
    snapshot: E2eAcceptanceSnapshot | None = None
    required_case_ids: list[str] = Field(default_factory=list)
    parent_run_id: str | None = None
    case_ids: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    grep: str = ""
    timeout_sec: float = Field(default=600.0, gt=0)
    env_overrides: dict[str, str] = Field(default_factory=dict)


class E2eRunLease:
    """Non-blocking POSIX flock lease protecting a single E2E run's execution and recovery."""

    def __init__(self, lock_file: Path) -> None:
        self.lock_file = lock_file
        self._fd: int | None = None

    def acquire(self) -> None:
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise RunLockBusyError(run_id=self.lock_file.parent.name) from exc
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> E2eRunLease:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


@dataclass
class _ActiveProcess:
    requirement_id: str
    e2e_run_id: str
    pgid: int
    worktree_path: Path
    canceled: bool = False
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)


def _prepare_node_modules(repo_path: Path, worktree_path: Path) -> Callable[[], None]:
    """Reuse main repo's node_modules via temporary symlink when worktree lacks one."""
    wt_nm = worktree_path / "node_modules"
    repo_nm = repo_path / "node_modules"
    if wt_nm.exists() or wt_nm.is_symlink() or not repo_nm.is_dir():
        return lambda: None
    wt_nm.symlink_to(repo_nm, target_is_directory=True)

    def _cleanup() -> None:
        if wt_nm.is_symlink():
            wt_nm.unlink(missing_ok=True)

    return _cleanup


def _resolve_af_e2e_cmd(worktree_path: Path) -> list[str]:
    bin_path = worktree_path / "node_modules" / ".bin" / "af-e2e"
    if bin_path.exists():
        return [str(bin_path), "run"]
    return ["yarn", "--silent", "af-e2e", "run"]


def _write_pid_file(output_dir: Path, payload: dict[str, Any]) -> Path:
    pid_file = output_dir / "runner.pid.json"
    pid_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return pid_file


def _read_pid_file(output_dir: Path) -> dict[str, Any] | None:
    pid_file = output_dir / "runner.pid.json"
    if not pid_file.is_file():
        return None
    try:
        data = json.loads(pid_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _remove_pid_file(output_dir: Path) -> None:
    (output_dir / "runner.pid.json").unlink(missing_ok=True)


def _build_summary_from_report(
    config: E2eRunConfig,
    *,
    sequence: int,
    report: E2eReportSummaryV1,
) -> tuple[E2eRunSummary, E2eRunDetail]:
    execution_complete = is_report_execution_complete(report)
    if report.execution_status == "interrupted":
        run_status: E2eRunStatus = "interrupted"
        execution_complete = False
    elif report.counts.error > 0:
        run_status = "error"
    elif report.counts.failed > 0:
        run_status = "failed"
    else:
        run_status = "passed"

    required_ids = list(config.required_case_ids)
    case_map = {c.case_id: c for c in report.cases}
    matched_required = [cid for cid in required_ids if cid in case_map]
    missing_required = [cid for cid in required_ids if cid not in case_map]
    skipped_required = [cid for cid in matched_required if case_map[cid].status == "skipped"]
    required_all_passed = (
        bool(required_ids)
        and not missing_required
        and not skipped_required
        and all(case_map[cid].status == "passed" for cid in matched_required)
    )

    summary = E2eRunSummary(
        e2e_run_id=config.e2e_run_id,
        sequence=sequence,
        requirement_id=config.requirement_id,
        repo_id=config.repo_id,
        purpose=config.purpose,
        origin="local_run",
        scope=report.scope or config.scope,
        base_url=report.base_url or config.base_url,
        auth_mode=report.auth_mode or "none",
        status=run_status,
        counts=report.counts,
        duration_ms=report.duration_ms,
        snapshot=report.snapshot or config.snapshot,
        environment_confirmed=config.environment_confirmed,
        execution_complete=execution_complete,
        planned_case_count=report.planned_case_count,
        matched_required_case_ids=matched_required,
        missing_required_case_ids=missing_required,
        skipped_required_case_ids=skipped_required,
        required_all_passed=required_all_passed,
        parent_run_id=config.parent_run_id,
        report_dir=str(config.output_dir),
        started_at=report.started_at,
        finished_at=report.finished_at,
    )
    return summary, E2eRunDetail(summary=summary, cases=report.cases)


class E2eRunner:
    """Drives local `af-e2e run` subprocesses under process-group isolation and SQLite state tracking."""

    def __init__(self, store: RequirementStore) -> None:
        self.store = store
        self._active: dict[tuple[str, str], _ActiveProcess] = {}

    async def execute(self, config: E2eRunConfig) -> E2eRunSummary:
        config.output_dir.mkdir(parents=True, exist_ok=True)
        lease = E2eRunLease(config.output_dir / "runner.lock")
        lease.acquire()
        started_at = datetime.now(timezone.utc)
        def cleanup_nm() -> None:
            return None
        key = (config.requirement_id, config.e2e_run_id)
        seq = 1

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
            saved_queued = self.store.save_e2e_run(queued, assign_sequence=True)
            seq = saved_queued.sequence

            running = saved_queued.model_copy(update={"status": "running"})
            self.store.save_e2e_run(running, assign_sequence=False)

            cleanup_nm = _prepare_node_modules(config.repo_path, config.worktree_path)

            manifest_path: Path | None = None
            if config.snapshot is not None and config.required_case_ids:
                manifest = E2eAcceptanceManifestV1(
                    requirement_id=config.requirement_id,
                    repo_id=config.repo_id,
                    snapshot=config.snapshot,
                    required_case_ids=config.required_case_ids,
                )
                manifest_path = config.output_dir / "manifest.json"
                manifest_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")

            cmd = [
                *_resolve_af_e2e_cmd(config.worktree_path),
                "--req",
                config.requirement_id,
                "--run-id",
                config.e2e_run_id,
                "--repo-id",
                config.repo_id,
                "--scope",
                config.scope,
                "--base-url",
                config.base_url,
                "--output-dir",
                str(config.output_dir),
            ]
            if manifest_path is not None:
                cmd.extend(["--manifest", str(manifest_path)])
            for cid in config.case_ids:
                cmd.extend(["--case-id", cid])
            for tag in config.tags:
                cmd.extend(["--tag", tag])
            if config.grep:
                cmd.extend(["--grep", config.grep])

            env = {
                **os.environ,
                **config.env_overrides,
                "E2E_OUTPUT_DIR": str(config.output_dir),
            }

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(config.worktree_path),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            pgid = os.getpgid(proc.pid)
            active = _ActiveProcess(
                requirement_id=config.requirement_id,
                e2e_run_id=config.e2e_run_id,
                pgid=pgid,
                worktree_path=config.worktree_path,
            )
            self._active[key] = active
            _write_pid_file(
                config.output_dir,
                {
                    "pid": proc.pid,
                    "pgid": pgid,
                    "requirement_id": config.requirement_id,
                    "e2e_run_id": config.e2e_run_id,
                    "worktree_path": str(config.worktree_path),
                },
            )

            comm_task = asyncio.create_task(proc.communicate())
            cancel_task = asyncio.create_task(active.cancel_event.wait())
            done, pending = await asyncio.wait(
                {comm_task, cancel_task},
                timeout=config.timeout_sec,
                return_when=asyncio.FIRST_COMPLETED,
            )

            if active.canceled:
                if not comm_task.done():
                    await terminate_pgid_and_verify(pgid, config.worktree_path)
                    comm_task.cancel()
                    try:
                        await comm_task
                    except (asyncio.CancelledError, ProcessLookupError):
                        pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except (TimeoutError, ProcessLookupError):
                    pass
                cancel_task.cancel()
                finished_at = datetime.now(timezone.utc)
                canceled_summary = running.model_copy(
                    update={
                        "status": "canceled",
                        "execution_complete": False,
                        "finished_at": finished_at,
                        "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
                    }
                )
                return self.store.save_e2e_run(canceled_summary, assign_sequence=False)

            if comm_task not in done:
                # Timed out
                cancel_task.cancel()
                await terminate_pgid_and_verify(pgid, config.worktree_path)
                comm_task.cancel()
                try:
                    await comm_task
                except (asyncio.CancelledError, ProcessLookupError):
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except (TimeoutError, ProcessLookupError):
                    pass
                finished_at = datetime.now(timezone.utc)
                timed_out_summary = running.model_copy(
                    update={
                        "status": "timed_out",
                        "execution_complete": False,
                        "error_message": f"E2E runner timed out after {config.timeout_sec}s.",
                        "finished_at": finished_at,
                        "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
                    }
                )
                return self.store.save_e2e_run(timed_out_summary, assign_sequence=False)

            cancel_task.cancel()
            _, stderr_bytes = comm_task.result()

            summary_path = config.output_dir / "summary.json"
            if summary_path.is_file():
                report = E2eReportSummaryV1.model_validate_json(
                    summary_path.read_text(encoding="utf-8")
                )
                final_summary, detail = _build_summary_from_report(
                    config, sequence=seq, report=report
                )
                return self.store.save_e2e_run(final_summary, detail=detail, assign_sequence=False)

            finished_at = datetime.now(timezone.utc)
            stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
            err_summary = running.model_copy(
                update={
                    "status": "error",
                    "execution_complete": False,
                    "error_message": (stderr_text[:500] if stderr_text else f"Runner exited with code {proc.returncode} without summary.json"),
                    "finished_at": finished_at,
                    "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
                }
            )
            return self.store.save_e2e_run(err_summary, assign_sequence=False)
        except Exception as exc:
            finished_at = datetime.now(timezone.utc)
            try:
                existing, _ = self.store.get_e2e_run(config.requirement_id, config.e2e_run_id)
                if existing.status in {"queued", "running"}:
                    failed_summary = existing.model_copy(
                        update={
                            "status": "error",
                            "execution_complete": False,
                            "error_message": str(exc)[:500],
                            "finished_at": finished_at,
                        }
                    )
                    self.store.save_e2e_run(failed_summary, assign_sequence=False)
            except KeyError:
                pass
            raise
        finally:
            self._active.pop(key, None)
            _remove_pid_file(config.output_dir)
            cleanup_nm()
            lease.release()

    async def cancel(self, requirement_id: str, e2e_run_id: str) -> bool:
        """Request cooperative/process-group cancellation for an active run."""
        active = self._active.get((requirement_id, e2e_run_id))
        if active is None:
            return False
        active.canceled = True
        active.cancel_event.set()
        await terminate_pgid_and_verify(active.pgid, active.worktree_path)
        return True


async def recover_stale_e2e_runs(
    store: RequirementStore,
    output_root: Path,
) -> list[E2eRunSummary]:
    """Lease-safe startup recovery (R18): never batch-reset; acquire lease, verify pgid, mark interrupted."""
    recovered: list[E2eRunSummary] = []
    candidates = store.list_incomplete_e2e_runs()
    for candidate in candidates:
        run_output_dir = (
            Path(candidate.report_dir)
            if candidate.report_dir
            else output_root / candidate.requirement_id / candidate.e2e_run_id
        )
        lease = E2eRunLease(run_output_dir / "runner.lock")
        try:
            lease.acquire()
        except RunLockBusyError:
            # Another worker still holds the lease; leave untouched.
            continue

        try:
            latest, _ = store.get_e2e_run(candidate.requirement_id, candidate.e2e_run_id)
            if latest.status not in {"queued", "running"}:
                continue

            pid_info = _read_pid_file(run_output_dir)
            if pid_info is not None:
                pgid = pid_info.get("pgid")
                wt_raw = pid_info.get("worktree_path")
                wt_path = Path(wt_raw) if isinstance(wt_raw, str) and wt_raw else None
                if isinstance(pgid, int) and pgid > 0 and is_pgid_alive(pgid):
                    await terminate_pgid_and_verify(pgid, wt_path)

            interrupted = latest.model_copy(
                update={
                    "status": "interrupted",
                    "execution_complete": False,
                    "finished_at": max(datetime.now(timezone.utc), latest.started_at),
                    "error_message": "Runner interrupted before completion; recovered via lease check.",
                }
            )
            saved = store.save_e2e_run(interrupted, assign_sequence=False)
            _remove_pid_file(run_output_dir)
            recovered.append(saved)
        finally:
            lease.release()
    return recovered


def cleanup_e2e_artifacts(
    store: RequirementStore,
    requirement_id: str,
    *,
    keep_last: int = 10,
) -> list[Path]:
    """Rolling cleanup of old E2E output directories beyond `keep_last` (diagnostic runs pruned first)."""
    import shutil

    runs = store.list_e2e_runs(requirement_id)
    if len(runs) <= keep_last:
        return []
    excess = len(runs) - keep_last
    # Prune oldest diagnostic runs first, then oldest acceptance runs.
    ordered = sorted(
        runs,
        key=lambda r: (0 if r.purpose == "diagnostic" else 1, r.sequence),
    )
    removed: list[Path] = []
    for run in ordered[:excess]:
        if run.status in {"queued", "running"} or not run.report_dir:
            continue
        target = Path(run.report_dir)
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            removed.append(target)
    return removed
