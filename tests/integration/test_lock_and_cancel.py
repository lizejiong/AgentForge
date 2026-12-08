"""Integration tests for POSIX fcntl.flock RunLock, multi-run parallelism, and two-phase cancel."""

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

from agentforge.kernel.lock import RunLockBusyError, find_processes_using_dir
from agentforge.kernel.store import ActivePgidEntry, RunLockRecord
from tests.integration.helpers import create_run, init_sample_git_repo, mock_workflow
from tests.mocks.mock_adapter import MockResponse, clean_review


async def test_multi_run_parallel_and_sigstop_file_lock_prevents_dual_executor(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path)
    ctrl = mock_workflow(repo, lambda d: clean_review() if d.step_key == "S3-CR" else MockResponse(text_output="done"))

    # Two independent runs execute concurrently without lock collision
    r1 = create_run(ctrl, "verify", "par-a")
    r2 = create_run(ctrl, "verify", "par-b")
    res1, res2 = await asyncio.gather(ctrl.execute_run(r1.run_id), ctrl.execute_run(r2.run_id))
    assert res1.status == "COMPLETED" and res2.status == "COMPLETED"

    # SIGSTOP + stale heartbeat (>15s) still blocks takeover via POSIX fcntl.flock
    r3 = create_run(ctrl, "verify", "sigstop")
    lock_file = ctrl._engine_for_run(r3).run_lock_file(r3.run_slug)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    ready_file, release_file = tmp_path / "holder_ready", tmp_path / "holder_release"
    holder_code = (
        f"import fcntl, os, pathlib, time\n"
        f"fd = os.open({str(lock_file)!r}, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)\n"
        f"fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        f"pathlib.Path({str(ready_file)!r}).write_text(str(os.getpid()))\n"
        f"while not pathlib.Path({str(release_file)!r}).exists(): time.sleep(0.05)\n"
        f"fcntl.flock(fd, fcntl.LOCK_UN); os.close(fd)\n"
    )
    holder = subprocess.Popen([sys.executable, "-c", holder_code])
    try:
        for _ in range(100):
            if ready_file.exists():
                break
            time.sleep(0.05)
        assert ready_file.exists()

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

        with pytest.raises(RunLockBusyError) as exc_info:
            await ctrl.resume(r3.run_id, background=False)
        assert exc_info.value.possibly_stuck is True and exc_info.value.owner_pid == holder.pid

        snap = ctrl.get_status(r3.run_id)
        assert snap.lock.locked is True and snap.lock.possibly_stuck is True

        os.kill(holder.pid, signal.SIGCONT)
        release_file.write_text("go")
        holder.wait(timeout=5)
    finally:
        try:
            os.kill(holder.pid, signal.SIGCONT)
            holder.kill()
        except ProcessLookupError:
            pass

    assert (await ctrl.resume(r3.run_id, background=False)).status == "COMPLETED"


async def test_two_phase_cancel_normal_and_setsid_escaped_process_preserves_worktree(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path)
    started_flag = tmp_path / "agent_started"

    def _slow_handler(d):
        if d.step_key == "S3-CR":
            return MockResponse(
                custom_python_code=f"import pathlib, time; pathlib.Path({str(started_flag)!r}).write_text('1'); time.sleep(20)",
                structured_output={"summary": "ok", "findings": []},
            )
        return MockResponse()

    ctrl = mock_workflow(repo, _slow_handler)
    r_norm = create_run(ctrl, "verify", "cancel-ok")
    exec_task = asyncio.create_task(ctrl.execute_run(r_norm.run_id))

    for _ in range(100):
        if started_flag.exists():
            break
        await asyncio.sleep(0.05)
    assert started_flag.exists()

    assert (await ctrl.request_cancel(r_norm.run_id)).status == "CANCELING"
    assert (await asyncio.wait_for(exec_task, timeout=15)).status == "CANCELED"

    # Escaped setsid process occupying a worktree triggers CANCEL_PENDING_CLEANUP and preserves worktree
    r_esc = create_run(ctrl, "verify", "cancel-escaped")
    _, task_wt = ctrl._engine_for_run(r_esc).git.create_task_worktree(r_esc.run_slug, "TASK-ESC", from_sha=r_esc.base_commit_sha)
    escaped_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=str(task_wt), start_new_session=True)
    try:
        assert escaped_proc.pid in find_processes_using_dir(task_wt)
        ctrl.store.upsert_run_lock(
            RunLockRecord(
                run_id=r_esc.run_id,
                owner_pid=999999,
                owner_start_time="dead:0",
                surface="cli",
                active_pgids=[ActivePgidEntry(pgid=999998, pid=999998, start_time="dead:0", worktree_path=str(task_wt))],
                acquired_at=r_esc.created_at,
                heartbeat_at=r_esc.created_at,
            )
        )
        esc_res = await ctrl.request_cancel(r_esc.run_id)
        assert esc_res.status == "CANCEL_PENDING_CLEANUP" and "进程清理待确认" in esc_res.message
        assert task_wt.exists()

        escaped_proc.terminate()
        escaped_proc.wait(timeout=5)
    finally:
        if escaped_proc.poll() is None:
            escaped_proc.kill()
            escaped_proc.wait(timeout=5)

    cleaned = await ctrl.clean_worktrees(run_id=r_esc.run_id)
    assert any("CANCELED" in c for c in cleaned) and not task_wt.exists()
    assert ctrl.get_status(r_esc.run_id).status == "CANCELED"
