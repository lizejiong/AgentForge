"""PID persistence, report validation, process reaping, startup recovery, and artifact cleanup helpers."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentforge.e2e._dynamic_port import reconcile_port, runtime_identity
from agentforge.e2e._runner_env import (
    E2eRunConfig,
    E2eRunLease,
)
from agentforge.e2e.acceptance import is_report_execution_complete
from agentforge.e2e.models import E2eReportSummaryV1, E2eRunDetail, E2eRunStatus, E2eRunSummary
from agentforge.e2e.snapshot import snapshots_match
from agentforge.kernel.filesystem import atomic_text
from agentforge.kernel.lock import (
    RunLockBusyError,
    TerminationResult,
    find_processes_using_dir,
    is_pgid_alive,
    is_pid_matching,
    terminate_pgid_and_verify,
)
from agentforge.requirements.store import RequirementStore


def _write_pid_file(output_dir: Path, payload: dict[str, Any]) -> Path:
    pid_file = output_dir / "runner.pid.json"
    atomic_text(pid_file, json.dumps(payload, indent=2))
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


def _validate_report_identity(
    config: E2eRunConfig,
    report: E2eReportSummaryV1,
    returncode: int | None,
) -> str | None:
    """Verify subprocess exit code and report identity match `config`; return error string if invalid."""
    if returncode not in (0, 1):
        return f"Runner exited with unexpected code {returncode}."
    if report.e2e_run_id != config.e2e_run_id:
        return (
            f"Report e2e_run_id mismatch: expected {config.e2e_run_id!r}, got {report.e2e_run_id!r}"
        )
    if report.requirement_id != config.requirement_id:
        return (
            f"Report requirement_id mismatch: expected {config.requirement_id!r}, got {report.requirement_id!r}"
        )
    if config.purpose == "acceptance":
        if config.snapshot is not None:
            if report.snapshot is None:
                return "Formal acceptance report is missing snapshot."
            if not snapshots_match(report.snapshot, config.snapshot):
                return "Report snapshot mismatch with dispatched manifest."
        if report.repo_id is None:
            return "Formal acceptance report is missing repo_id."
    if report.repo_id is not None and report.repo_id != config.repo_id:
        return f"Report repo_id mismatch: expected {config.repo_id!r}, got {report.repo_id!r}"
    if report.scope is not None and report.scope != config.scope:
        return f"Report scope mismatch: expected {config.scope!r}, got {report.scope!r}"
    if config.resolved_frontend_service_mode() == "managed" and config.managed_port_mode == "auto" and not report.base_url:
        return "Managed auto port report is missing its actual base_url."
    if (
        report.base_url is not None
        and report.base_url.rstrip("/") != config.base_url.rstrip("/")
    ):
        return (
            f"Report base_url mismatch: expected {config.base_url!r}, got {report.base_url!r}"
        )
    if returncode == 0 and (report.counts.failed > 0 or report.counts.error > 0):
        return "Runner exited 0 despite failed/error cases in summary.json."
    if (
        returncode == 1
        and report.execution_status == "completed"
        and report.counts.failed == 0
        and report.counts.error == 0
    ):
        return "Runner exited 1 despite zero failed/error cases in summary.json."
    return None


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

    # Preserve report's own identity fields strictly; never patch missing snapshot/repo_id from config.
    summary = E2eRunSummary(
        e2e_run_id=report.e2e_run_id,
        sequence=sequence,
        requirement_id=report.requirement_id,
        repo_id=(report.repo_id or "").strip(),
        purpose=config.purpose,
        origin="local_run",
        scope=report.scope or "req",
        base_url=(report.base_url or "").strip(),
        auth_mode=report.auth_mode or "none",
        status=run_status,
        counts=report.counts,
        duration_ms=report.duration_ms,
        snapshot=report.snapshot,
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


def _owns_group(info: dict[str, Any], prefix: str) -> bool:
    pid = info.get(prefix + "pid")
    start = info.get(prefix + "start")
    if type(pid) is not int or pid <= 1 or pid != info.get(prefix + "pgid"):
        return False
    if not isinstance(start, str) or not start or not is_pid_matching(pid, start):
        return False
    try:
        return os.getpgid(pid) == pid
    except (AttributeError, OSError):
        return False


async def recover_stale_e2e_runs(
    store: RequirementStore,
    output_root: Path,
) -> list[E2eRunSummary]:
    """Lease-safe startup recovery (R18): never batch-reset; acquire lease, verify pgids, mark interrupted."""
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
            continue

        try:
            latest, _ = store.get_e2e_run(candidate.requirement_id, candidate.e2e_run_id)
            incomplete = latest.status in {"queued", "running"}
            if not incomplete and not latest.cleanup_pending:
                continue

            term_res: TerminationResult | None = None
            dev_term_res: TerminationResult | None = None
            pid_info = _read_pid_file(run_output_dir)
            uncertain = pid_info is None and (latest.status == "running" or latest.cleanup_pending)
            if pid_info is not None:
                uncertain |= any(pid_info.get(key) != value for key, value in (
                    ("requirement_id", latest.requirement_id), ("e2e_run_id", latest.e2e_run_id)))
                recorded_runtime = pid_info.get("runtime_id")
                uncertain |= recorded_runtime is not None and recorded_runtime != runtime_identity()
                uncertain |= bool(pid_info.get("dev_spawn_pending") or pid_info.get("runner_spawn_pending"))
                # Never signal based on an untrusted/mismatched runtime or resource identity.
                if not uncertain:
                    wt_raw = pid_info.get("worktree_path")
                    wt_path = Path(wt_raw) if isinstance(wt_raw, str) and wt_raw else None
                    if not hasattr(os, "killpg"):
                        # Windows Job Objects are kill-on-close. A matching old PID
                        # is uncertainty, never an invitation to terminate it.
                        uncertain = any(
                            type(pid_info.get(prefix + "pid")) is int
                            and (not isinstance(pid_info.get(prefix + "start"), str)
                                 or is_pid_matching(pid_info[prefix + "pid"], pid_info[prefix + "start"]))
                            for prefix in ("", "dev_server_")
                            if not prefix or pid_info.get("dev_server_managed") is True
                        )
                    else:
                        pgid = pid_info.get("pgid")
                        if isinstance(pgid, int) and pgid > 0 and is_pgid_alive(pgid):
                            if _owns_group(pid_info, ""):
                                term_res = await terminate_pgid_and_verify(pgid, wt_path)
                            else:
                                uncertain = True
                        if pid_info.get("dev_server_managed") is True:
                            dev_pgid = pid_info.get("dev_server_pgid")
                            if isinstance(dev_pgid, int) and dev_pgid > 0 and is_pgid_alive(dev_pgid):
                                if _owns_group(pid_info, "dev_server_"):
                                    dev_term_res = await terminate_pgid_and_verify(dev_pgid, wt_path)
                                else:
                                    uncertain = True

                    if pid_info.get("managed_port") is not None:
                        uncertain |= any(r is not None and not r.pgid_exited for r in (term_res, dev_term_res))
                        uncertain |= wt_path is None or bool(find_processes_using_dir(wt_path))
                        if not uncertain:
                            uncertain = not reconcile_port(store.root / "e2e_locks" / "ports", pid_info)
                    else:
                        uncertain |= any(r is not None and not r.fully_clean for r in (term_res, dev_term_res))

            if incomplete:
                interrupted = latest.model_copy(
                    update={
                        "status": "interrupted",
                        "execution_complete": False,
                        "finished_at": max(datetime.now(timezone.utc), latest.started_at),
                        "cleanup_pending": uncertain,
                        "error_message": (
                            "Runner interrupted. Cleanup pending: process ownership or exit unconfirmed."
                            if uncertain else "Runner interrupted before completion; recovered via lease check."
                        ),
                    }
                )
                recovered.append(store.update_e2e_run_state(interrupted))
            elif not uncertain:
                store.reconcile_e2e_cleanup(latest.requirement_id, latest.e2e_run_id)
            if not uncertain:
                _remove_pid_file(run_output_dir)
        finally:
            lease.release()
    return recovered


def cleanup_e2e_artifacts(
    store: RequirementStore,
    requirement_id: str,
    *,
    keep_last: int = 10,
) -> list[Path]:
    """Keep evidence until ownership and reference checks can prove deletion safe.

    A count limit alone cannot distinguish formal evidence from unreferenced
    diagnostics, especially after restart. Feedback and acceptance records
    may refer to either kind of output, and old rows lack ownership metadata.
    Preserve all existing evidence until absence of references is provable.
    """
    return []
