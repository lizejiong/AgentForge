"""Unit and subprocess integration tests for Batch 2C E2eRunner, worktree isolation, and lease-safe recovery."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentforge.e2e.models import (
    E2eCaseAttempt,
    E2eCaseResult,
    E2eCounts,
    E2ePlannedCase,
    E2eReportSummaryV1,
    E2eRunSummary,
    E2eTestPlan,
)
from agentforge.e2e.runner import (
    E2eRunConfig,
    E2eRunLease,
    E2eRunner,
    cleanup_e2e_artifacts,
    recover_stale_e2e_runs,
)
from agentforge.e2e.snapshot import build_acceptance_snapshot
from agentforge.kernel.lock import is_pgid_alive
from agentforge.requirements.models import (
    AcceptanceItem,
    DeliveryPlan,
    PlannedRepository,
    RequirementItem,
    RequirementRecord,
)
from agentforge.requirements.store import RequirementStore


def _init_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=path, check=True)
    (path / "README.md").write_text("# app\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=path, check=True, capture_output=True, text=True
    )
    return res.stdout.strip()


def _setup_store_with_req(tmp_path: Path) -> tuple[RequirementStore, Path, Path, str]:
    repo_path = tmp_path / "repo"
    sha = _init_git_repo(repo_path)
    # Main repo has node_modules; worktree does NOT
    (repo_path / "node_modules" / ".bin").mkdir(parents=True)

    worktree_path = tmp_path / "worktree"
    subprocess.run(
        ["git", "-C", str(repo_path), "worktree", "add", "--detach", str(worktree_path), sha],
        check=True,
        capture_output=True,
    )

    store = RequirementStore(tmp_path / "hub")
    plan = DeliveryPlan(
        goal="E2E runner test",
        repositories=[PlannedRepository(repo_id="web-app", role="write", scope="UI")],
        requirements=[
            RequirementItem(id="REQ-1", title="Login", description="Login", repo_ids=["web-app"])
        ],
        acceptance=[
            AcceptanceItem(
                id="AC-1",
                description="Login",
                req_ids=["REQ-1"],
                repo_ids=["web-app"],
                scope="repository",
                required=True,
            )
        ],
        e2e_test_plan=E2eTestPlan(
            enabled=True,
            target_repo_id="web-app",
            cases=[
                E2ePlannedCase(
                    case_id="REQ-1-UI",
                    ac_ids=["AC-1"],
                    action="create",
                    target_path="e2e/specs/req1.spec.yaml",
                    summary="Login",
                    required=True,
                    kind="web_ui",
                )
            ],
        ),
    )
    store.create(
        RequirementRecord(
            requirement_id="req_run_1",
            project_id="proj",
            title="Runner Test",
            created_at="2026-12-16T10:00:00+00:00",
            approved_at="2026-12-16T10:01:00+00:00",
            candidates=[],
            sources=[],
            plan=plan,
        )
    )
    return store, repo_path, worktree_path, sha


def _write_fake_af_e2e(bin_dir: Path, script_body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "af-e2e"
    exe.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IRUSR)


def _sample_summary_json(
    *,
    req_id: str,
    run_id: str,
    passed: bool = True,
    execution_status: str = "completed",
) -> str:
    t0 = datetime.now(timezone.utc) - timedelta(seconds=5)
    status = "passed" if passed else "failed"
    rep = E2eReportSummaryV1(
        e2e_run_id=run_id,
        requirement_id=req_id,
        repo_id="web-app",
        scope="req",
        base_url="http://localhost:5173",
        counts=E2eCounts(total=1, passed=1 if passed else 0, failed=0 if passed else 1),
        duration_ms=250,
        execution_status=execution_status,  # type: ignore[arg-type]
        planned_case_count=1,
        started_at=t0,
        finished_at=t0 + timedelta(seconds=1),
        cases=[
            E2eCaseResult(
                case_id="REQ-1-UI",
                slug="req-1-ui",
                name="Login",
                status=status,  # type: ignore[arg-type]
                duration_ms=250,
                attempts=[E2eCaseAttempt(attempt=1, status=status, duration_ms=250)],  # type: ignore[arg-type]
            )
        ],
    )
    return rep.model_dump_json()


@pytest.mark.asyncio
async def test_runner_passed_worktree_isolation_and_node_modules_reuse(tmp_path: Path) -> None:
    store, repo_path, worktree_path, sha = _setup_store_with_req(tmp_path)
    plan = store.get("req_run_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": sha}, plan.e2e_test_plan, revision=1)

    report_payload = _sample_summary_json(req_id="req_run_1", run_id="e2e_pass_1", passed=True)
    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import os, pathlib, sys
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
assert "--manifest" in sys.argv
(out / "summary.json").write_text({report_payload!r}, encoding="utf-8")
""",
    )

    out_dir = store.root / "e2e_runs" / "req_run_1" / "e2e_pass_1"
    runner = E2eRunner(store)
    result = await runner.execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_pass_1",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=out_dir,
            base_url="http://localhost:5173",
            environment_confirmed=True,
            snapshot=snap,
            required_case_ids=["REQ-1-UI"],
        )
    )

    assert result.status == "passed"
    assert result.origin == "local_run"
    assert result.execution_complete is True
    assert result.required_all_passed is True
    assert (out_dir / "manifest.json").is_file()
    assert not (worktree_path / "node_modules").exists()
    assert not (worktree_path / "node_modules").is_symlink()

    porcelain = subprocess.run(
        ["git", "-C", str(worktree_path), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert porcelain == ""


@pytest.mark.asyncio
async def test_runner_failed_and_error_without_summary(tmp_path: Path) -> None:
    store, repo_path, worktree_path, sha = _setup_store_with_req(tmp_path)
    plan = store.get("req_run_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": sha}, plan.e2e_test_plan, revision=1)

    # 1. Failed test exit code 1 with summary.json
    fail_payload = _sample_summary_json(req_id="req_run_1", run_id="e2e_fail_1", passed=False)
    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import os, pathlib, sys
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
(out / "summary.json").write_text({fail_payload!r}, encoding="utf-8")
sys.exit(1)
""",
    )
    runner = E2eRunner(store)
    res_fail = await runner.execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_fail_1",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=store.root / "e2e_runs" / "req_run_1" / "e2e_fail_1",
            base_url="http://localhost:5173",
            snapshot=snap,
            required_case_ids=["REQ-1-UI"],
        )
    )
    assert res_fail.status == "failed"
    assert res_fail.execution_complete is True
    assert res_fail.required_all_passed is False

    # 2. Crash without summary.json -> error
    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        """
import sys
sys.stderr.write("fatal runner crash\\n")
sys.exit(2)
""",
    )
    res_err = await runner.execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_err_1",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=store.root / "e2e_runs" / "req_run_1" / "e2e_err_1",
            base_url="http://localhost:5173",
        )
    )
    assert res_err.status == "error"
    assert res_err.execution_complete is False
    assert "fatal runner crash" in res_err.error_message


@pytest.mark.asyncio
async def test_runner_cancel_and_timeout_kill_process_group(tmp_path: Path) -> None:
    store, repo_path, worktree_path, _ = _setup_store_with_req(tmp_path)
    pgid_marker = tmp_path / "child_pgid.txt"

    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import os, pathlib, time
pathlib.Path({str(pgid_marker)!r}).write_text(str(os.getpgid(0)), encoding="utf-8")
time.sleep(60)
""",
    )

    runner = E2eRunner(store)
    out_cancel = store.root / "e2e_runs" / "req_run_1" / "e2e_cancel_1"
    task = asyncio.create_task(
        runner.execute(
            E2eRunConfig(
                requirement_id="req_run_1",
                e2e_run_id="e2e_cancel_1",
                repo_id="web-app",
                repo_path=repo_path,
                worktree_path=worktree_path,
                output_dir=out_cancel,
                base_url="http://localhost:5173",
                timeout_sec=30.0,
            )
        )
    )

    for _ in range(50):
        if pgid_marker.is_file():
            break
        await asyncio.sleep(0.05)
    assert pgid_marker.is_file()
    pgid = int(pgid_marker.read_text(encoding="utf-8"))
    assert is_pgid_alive(pgid)

    canceled = await runner.cancel("req_run_1", "e2e_cancel_1")
    assert canceled is True
    res_cancel = await task
    assert res_cancel.status == "canceled"
    assert res_cancel.execution_complete is False
    for _ in range(20):
        if not is_pgid_alive(pgid):
            break
        await asyncio.sleep(0.05)
    assert not is_pgid_alive(pgid)

    # Timeout test
    pgid_marker.unlink()
    res_to = await runner.execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_timeout_1",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=store.root / "e2e_runs" / "req_run_1" / "e2e_timeout_1",
            base_url="http://localhost:5173",
            timeout_sec=0.3,
        )
    )
    assert res_to.status == "timed_out"
    assert res_to.execution_complete is False
    if pgid_marker.is_file():
        assert not is_pgid_alive(int(pgid_marker.read_text(encoding="utf-8")))


@pytest.mark.asyncio
async def test_lease_safe_startup_recovery_and_rolling_cleanup(tmp_path: Path) -> None:
    store, _, worktree_path, _ = _setup_store_with_req(tmp_path)
    t0 = datetime.now(timezone.utc) - timedelta(seconds=5)

    # 1. Busy lease: another worker still holds runner.lock -> MUST NOT be reset
    busy_dir = store.root / "e2e_runs" / "req_run_1" / "e2e_busy"
    busy_dir.mkdir(parents=True)
    store.save_e2e_run(
        E2eRunSummary(
            e2e_run_id="e2e_busy",
            sequence=1,
            requirement_id="req_run_1",
            repo_id="web-app",
            status="running",
            report_dir=str(busy_dir),
            started_at=t0,
        )
    )
    active_lease = E2eRunLease(busy_dir / "runner.lock")
    active_lease.acquire()

    # 2. Orphaned run: lock is free, orphaned subprocess pgid is still alive -> kill pgid & mark interrupted
    orphan_dir = store.root / "e2e_runs" / "req_run_1" / "e2e_orphan"
    orphan_dir.mkdir(parents=True)
    orphan_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    orphan_pgid = os.getpgid(orphan_proc.pid)
    (orphan_dir / "runner.pid.json").write_text(
        json.dumps(
            {
                "pid": orphan_proc.pid,
                "pgid": orphan_pgid,
                "requirement_id": "req_run_1",
                "e2e_run_id": "e2e_orphan",
                "worktree_path": str(worktree_path),
            }
        ),
        encoding="utf-8",
    )
    store.save_e2e_run(
        E2eRunSummary(
            e2e_run_id="e2e_orphan",
            sequence=2,
            requirement_id="req_run_1",
            repo_id="web-app",
            status="running",
            report_dir=str(orphan_dir),
            started_at=t0,
        )
    )

    try:
        recovered = await recover_stale_e2e_runs(store, store.root / "e2e_runs")
    finally:
        active_lease.release()
        try:
            orphan_proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            orphan_proc.kill()

    assert [r.e2e_run_id for r in recovered] == ["e2e_orphan"]
    assert not is_pgid_alive(orphan_pgid)
    assert store.get_e2e_run("req_run_1", "e2e_busy")[0].status == "running"
    assert store.get_e2e_run("req_run_1", "e2e_orphan")[0].status == "interrupted"

    # 3. Rolling cleanup: add a diagnostic run + keep_last=1 -> diagnostic pruned first
    diag_dir = store.root / "e2e_runs" / "req_run_1" / "e2e_diag"
    diag_dir.mkdir(parents=True)
    (diag_dir / "summary.json").write_text("{}", encoding="utf-8")
    store.save_e2e_run(
        E2eRunSummary(
            e2e_run_id="e2e_diag",
            sequence=3,
            requirement_id="req_run_1",
            repo_id="web-app",
            purpose="diagnostic",
            status="passed",
            counts=E2eCounts(total=1, passed=1),
            execution_complete=True,
            planned_case_count=1,
            report_dir=str(diag_dir),
            started_at=t0,
            finished_at=t0 + timedelta(seconds=1),
        )
    )
    removed = cleanup_e2e_artifacts(store, "req_run_1", keep_last=2)
    assert diag_dir in removed
    assert not diag_dir.exists()
    assert len(store.list_e2e_runs("req_run_1")) == 3
