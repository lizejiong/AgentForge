"""Integration tests for POSIX fcntl.flock RunLock (SIGSTOP anti-dual-executor), multi-run parallelism, and two-phase cancel (TD §9.3 ①②)."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentforge.control.controller import WorkflowController
from agentforge.control.models import RunRequest
from agentforge.kernel.lock import RunLockBusyError, find_processes_using_dir
from agentforge.kernel.store import ActivePgidEntry, RunLockRecord
from tests.integration.helpers import init_sample_git_repo
from tests.mocks.mock_adapter import MockAgentAdapter, MockResponse


@pytest.mark.asyncio
async def test_multi_run_parallel_and_sigstop_file_lock_prevents_dual_executor(tmp_path: Path) -> None:
    """TD §9.3 ①:
    1. Two distinct runs execute in parallel without locking each other.
    2. Pausing the original executor via SIGSTOP while heartbeat is >15s stale MUST still reject
       `resume` via fcntl.flock (reporting possibly_stuck=True), and SIGCONT lets it finish cleanly.
    """
    repo = init_sample_git_repo(tmp_path)

    def _quick_verify_handler(d):
        if d.step_key == "S3-CR":
            return MockResponse(structured_output={"summary": "ok", "findings": []})
        return MockResponse(text_output="done")

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_quick_verify_handler),
    )

    # 1. Two independent runs execute concurrently without lock collision
    r1 = ctrl.create_run(RunRequest(project_id=ctrl.default_project.project_id, entry_mode="verify", hitl_mode="auto", slug_hint="par-a"))
    r2 = ctrl.create_run(RunRequest(project_id=ctrl.default_project.project_id, entry_mode="verify", hitl_mode="auto", slug_hint="par-b"))
    res1, res2 = await asyncio.gather(ctrl.execute_run(r1.run_id), ctrl.execute_run(r2.run_id))
    assert res1.status == "COMPLETED"
    assert res2.status == "COMPLETED"

    # 2. SIGSTOP + stale heartbeat (>15s) -> fcntl.flock MUST still refuse takeover!
    r3 = ctrl.create_run(RunRequest(project_id=ctrl.default_project.project_id, entry_mode="verify", hitl_mode="auto", slug_hint="sigstop"))
    engine = ctrl._engine_for_run(r3)
    lock_file = engine.run_lock_file(r3.run_slug)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    ready_file = tmp_path / "holder_ready"
    release_file = tmp_path / "holder_release"

    holder_code = f"""
import fcntl, os, pathlib, time
fd = os.open({str(lock_file)!r}, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
pathlib.Path({str(ready_file)!r}).write_text(str(os.getpid()))
while not pathlib.Path({str(release_file)!r}).exists():
    time.sleep(0.05)
fcntl.flock(fd, fcntl.LOCK_UN)
os.close(fd)
"""
    holder = subprocess.Popen([sys.executable, "-c", holder_code])
    try:
        # Wait until holder holds fcntl.flock
        for _ in range(100):
            if ready_file.exists():
                break
            time.sleep(0.05)
        assert ready_file.exists()

        # Backdate heartbeat_at by 30s (>15s) and SIGSTOP the holder process!
        stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
        ctrl.store.upsert_run_lock(
            RunLockRecord(
                run_id=r3.run_id,
                owner_pid=holder.pid,
                owner_start_time="fake-start",
                surface="cli",
                active_pgids=[],
                acquired_at=stale_ts,
                heartbeat_at=stale_ts,
            )
        )
        os.kill(holder.pid, signal.SIGSTOP)

        # Resume MUST be rejected immediately by POSIX fcntl.flock, reporting possibly_stuck=True
        with pytest.raises(RunLockBusyError) as exc_info:
            await ctrl.resume(r3.run_id, background=False)
        assert exc_info.value.possibly_stuck is True
        assert exc_info.value.owner_pid == holder.pid

        # Status snapshot also exposes possibly_stuck=True without taking over
        snap = ctrl.get_status(r3.run_id)
        assert snap.lock.locked is True
        assert snap.lock.possibly_stuck is True

        # Wake up holder with SIGCONT and let it release cleanly
        os.kill(holder.pid, signal.SIGCONT)
        release_file.write_text("go")
        holder.wait(timeout=5)
    finally:
        try:
            os.kill(holder.pid, signal.SIGCONT)
            holder.kill()
        except ProcessLookupError:
            pass

    # Now that original holder exited cleanly, resume succeeds!
    res3 = await ctrl.resume(r3.run_id, background=False)
    assert res3.status == "COMPLETED"


@pytest.mark.asyncio
async def test_two_phase_cancel_normal_and_setsid_escaped_process_preserves_worktree(tmp_path: Path) -> None:
    """TD §9.3 ②:
    1. Normal cooperative cancel terminates active PGID cleanly and transitions to CANCELED.
    2. Escaped `setsid` child process still occupying a task worktree causes CANCEL_PENDING_CLEANUP
       and PRESERVES the worktree until the process exits and `cancel`/`clean` confirms zero occupancy.
    """
    repo = init_sample_git_repo(tmp_path)

    # Part A: Normal cooperative cancel during an active long-running invocation
    started_flag = tmp_path / "agent_started"

    def _slow_handler(d):
        if d.step_key == "S3-CR":
            return MockResponse(
                custom_python_code=f"import pathlib, time; pathlib.Path({str(started_flag)!r}).write_text('1'); time.sleep(20)",
                structured_output={"summary": "ok", "findings": []},
            )
        return MockResponse()

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_slow_handler),
    )
    r_norm = ctrl.create_run(RunRequest(project_id=ctrl.default_project.project_id, entry_mode="verify", hitl_mode="auto", slug_hint="cancel-ok"))
    exec_task = asyncio.create_task(ctrl.execute_run(r_norm.run_id))

    for _ in range(100):
        if started_flag.exists():
            break
        await asyncio.sleep(0.05)
    assert started_flag.exists()

    cancel_res = await ctrl.request_cancel(r_norm.run_id)
    assert cancel_res.status == "CANCELING"
    final_norm = await asyncio.wait_for(exec_task, timeout=15)
    assert final_norm.status == "CANCELED"

    # Part B: Escaped `setsid` process occupying a task worktree -> CANCEL_PENDING_CLEANUP + worktree preserved!
    r_esc = ctrl.create_run(RunRequest(project_id=ctrl.default_project.project_id, entry_mode="verify", hitl_mode="auto", slug_hint="cancel-escaped"))
    engine = ctrl._engine_for_run(r_esc)
    _, task_wt = engine.git.create_task_worktree(r_esc.run_slug, "TASK-ESC", from_sha=r_esc.base_commit_sha)

    # Spawn a detached setsid process whose cwd is inside task_wt (simulating escaped background test process)
    escaped_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=str(task_wt),
        start_new_session=True,
    )
    try:
        # Confirm occupancy is detected
        assert escaped_proc.pid in find_processes_using_dir(task_wt)

        # Register dead/non-existent parent PGID referencing task_wt in run_locks
        ctrl.store.upsert_run_lock(
            RunLockRecord(
                run_id=r_esc.run_id,
                owner_pid=999999,
                owner_start_time="dead:0",
                surface="cli",
                active_pgids=[
                    ActivePgidEntry(
                        pgid=999998,
                        pid=999998,
                        start_time="dead:0",
                        worktree_path=str(task_wt),
                    )
                ],
                acquired_at=r_esc.created_at,
                heartbeat_at=r_esc.created_at,
            )
        )

        # Request cancel: MUST enter CANCEL_PENDING_CLEANUP and MUST NOT delete task_wt!
        esc_res = await ctrl.request_cancel(r_esc.run_id)
        assert esc_res.status == "CANCEL_PENDING_CLEANUP"
        assert "进程清理待确认" in esc_res.message
        assert task_wt.exists(), "Worktree MUST NOT be deleted while escaped process still occupies it!"

        # Terminate the escaped process and wait for exit
        escaped_proc.terminate()
        escaped_proc.wait(timeout=5)
    finally:
        if escaped_proc.poll() is None:
            escaped_proc.kill()
            escaped_proc.wait(timeout=5)

    # Now re-run `clean` -> confirms zero occupancy, removes worktree, transitions to CANCELED!
    cleaned = await ctrl.clean_worktrees(run_id=r_esc.run_id)
    assert any("CANCELED" in c for c in cleaned)
    assert not task_wt.exists()
    assert ctrl.get_status(r_esc.run_id).status == "CANCELED"
