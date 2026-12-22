"""Tests for single-machine concurrency limits, async requirement jobs, and restart recovery."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import httpx
import pytest

from agentforge.control.controller import WorkflowController
from agentforge.control.models import RunRequest
from agentforge.kernel.concurrency import (
    ConcurrencyLimits,
    ResourceLimiter,
    load_concurrency_limits,
)
from agentforge.kernel.lock import RunLock
from agentforge.kernel.store import EventLog
from agentforge.requirements.models import BusinessProject, Repository, RequirementRequest
from agentforge.requirements.store import RequirementStore
from agentforge.server.app import create_app
from agentforge.server.jobs import JobConflictError, RequirementJobManager
from agentforge.server.recovery import recover_interrupted_runs


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=path, check=True)
    (path / "app.py").write_text("print('ok')\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


def test_concurrency_profiles_and_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFORGE_MAX_CONCURRENT_RUNS", raising=False)
    monkeypatch.delenv("AGENTFORGE_MAX_CONCURRENT_WORKTREES", raising=False)
    monkeypatch.delenv("AGENTFORGE_MAX_CONCURRENT_E2E", raising=False)

    monkeypatch.setenv("AGENTFORGE_RESOURCE_PROFILE", "light")
    light = load_concurrency_limits()
    assert (light.max_concurrent_runs, light.max_concurrent_worktrees, light.max_concurrent_e2e) == (1, 2, 1)

    monkeypatch.setenv("AGENTFORGE_RESOURCE_PROFILE", "medium")
    med = load_concurrency_limits()
    assert (med.max_concurrent_runs, med.max_concurrent_worktrees, med.max_concurrent_e2e) == (3, 4, 2)

    monkeypatch.setenv("AGENTFORGE_RESOURCE_PROFILE", "high")
    monkeypatch.setenv("AGENTFORGE_MAX_CONCURRENT_RUNS", "5")
    high = load_concurrency_limits()
    assert (high.max_concurrent_runs, high.max_concurrent_worktrees, high.max_concurrent_e2e) == (5, 8, 3)


@pytest.mark.asyncio
async def test_resource_limiter_serializes_slots_and_emits_queue_event(tmp_path: Path) -> None:
    limiter = ResourceLimiter(ConcurrencyLimits("light", 1, 1, 1))
    log = EventLog(tmp_path / "events.jsonl", run_id="run_test")
    order: list[str] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def worker_one() -> None:
        async with limiter.run_slot(event_log=log):
            order.append("1-enter")
            first_entered.set()
            await release_first.wait()
            order.append("1-exit")

    async def worker_two() -> None:
        await first_entered.wait()
        async with limiter.run_slot(event_log=log):
            order.append("2-enter")

    t1 = asyncio.create_task(worker_one())
    t2 = asyncio.create_task(worker_two())
    await first_entered.wait()
    await asyncio.sleep(0.05)
    assert limiter.snapshot()["runs"]["active"] == 1
    assert limiter.snapshot()["runs"]["waiting"] == 1

    release_first.set()
    await asyncio.gather(t1, t2)

    assert order == ["1-enter", "1-exit", "2-enter"]
    events = log.read_since(0)
    assert any(e.event_type == "queue.waiting" for e in events)
    assert limiter.snapshot()["runs"]["active"] == 0
    assert limiter.snapshot()["runs"]["waiting"] == 0


@pytest.mark.asyncio
async def test_requirement_job_manager_prevents_duplicates_and_tracks_outcomes(tmp_path: Path) -> None:
    jobs = RequirementJobManager()
    log = EventLog(tmp_path / "req_events.jsonl", run_id="req_1")
    gate = asyncio.Event()

    async def slow_task() -> None:
        await gate.wait()

    job = jobs.start("req_1", "analyze", slow_task, event_log=log)
    assert job.status == "running"
    assert jobs.is_running("req_1", "analyze")

    with pytest.raises(JobConflictError):
        jobs.start("req_1", "analyze", slow_task, event_log=log)

    gate.set()
    await asyncio.sleep(0.05)
    finished = jobs.get(job.job_id)
    assert finished is not None
    assert finished.status == "completed"
    assert any(e.event_type == "requirement.job_finished" for e in log.read_since(0))

    async def failing_task() -> None:
        raise RuntimeError("boom: Authorization: Bearer sk-secret-token")

    failed_job = jobs.start("req_1", "td", failing_task, event_log=log)
    await asyncio.sleep(0.05)
    failed = jobs.get(failed_job.job_id)
    assert failed is not None
    assert failed.status == "failed"
    assert failed.error is not None
    assert "sk-secret-token" not in failed.error


@pytest.mark.asyncio
async def test_async_analyze_endpoint_returns_202_and_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_git_repo(tmp_path / "orders")
    hub = tmp_path / "hub"
    store = RequirementStore(hub)
    ctrl = WorkflowController(repo, surface="web")
    app = create_app(ctrl, port=8765, session_token="tok", requirement_store=store)
    req_ctrl = app.state.requirements

    req_ctrl.save_project(
        BusinessProject(
            project_id="sales",
            name="Sales",
            repositories=[Repository(repo_id="orders", path=repo, base_ref="HEAD")],
        )
    )
    record = req_ctrl.create(
        RequirementRequest(project_id="sales", title="Test async", description="Need async analyze"),
        [],
    )

    started = asyncio.Event()
    proceed = asyncio.Event()

    async def fake_analyze(requirement_id: str, feedback: str = "", images=()):
        started.set()
        await proceed.wait()
        return req_ctrl.store.get(requirement_id)

    monkeypatch.setattr(req_ctrl, "analyze", fake_analyze)

    headers = {"X-AF-Token": "tok"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        resp = await client.post(
            f"/api/requirements/{record.requirement_id}/analyze?background=true",
            headers=headers,
        )
        assert resp.status_code == 202
        job_id = resp.json()["job"]["job_id"]
        await started.wait()

        # Duplicate concurrent request returns 409 Conflict
        dup = await client.post(
            f"/api/requirements/{record.requirement_id}/analyze?background=true",
            headers=headers,
        )
        assert dup.status_code == 409

        proceed.set()
        for _ in range(30):
            jobs_resp = await client.get(f"/api/requirements/{record.requirement_id}/jobs")
            assert jobs_resp.status_code == 200
            matched = [j for j in jobs_resp.json()["jobs"] if j["job_id"] == job_id]
            if matched and matched[0]["status"] == "completed":
                break
            await asyncio.sleep(0.02)
        assert matched and matched[0]["status"] == "completed"


@pytest.mark.asyncio
async def test_recover_interrupted_runs_marks_unlocked_running_and_preserves_locked(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "orders")
    hub = tmp_path / "hub"
    store = RequirementStore(hub)
    ctrl = WorkflowController(repo, surface="web")
    app = create_app(ctrl, port=8765, session_token="tok", requirement_store=store)
    req_ctrl = app.state.requirements

    req_ctrl.save_project(
        BusinessProject(
            project_id="sales",
            name="Sales",
            repositories=[Repository(repo_id="orders", path=repo, base_ref="HEAD")],
        )
    )

    # Create two runs: one orphaned RUNNING (lock free), one actively locked RUNNING
    run_orphan = ctrl.create_run(RunRequest(project_id=ctrl.default_project.project_id, requirement_text="orphan"))
    ctrl.store.update_run(run_orphan.run_id, status="RUNNING")

    run_active = ctrl.create_run(RunRequest(project_id=ctrl.default_project.project_id, requirement_text="active"))
    ctrl.store.update_run(run_active.run_id, status="RUNNING")
    engine_active = ctrl._engine_for_run(run_active)
    live_lock = RunLock(engine_active.run_lock_file(run_active.run_slug), ctrl.store, run_active.run_id)
    live_lock.acquire()

    try:
        recovered = await recover_interrupted_runs(req_ctrl, auto_resume=False)
        assert any(item["run_id"] == run_orphan.run_id and item["action"] == "marked_recoverable" for item in recovered)
        assert not any(item["run_id"] == run_active.run_id for item in recovered)

        orphan_after = ctrl.store.get_run(run_orphan.run_id)
        assert orphan_after is not None
        assert orphan_after.status == "FAILED"
        assert orphan_after.pause_reason == "SERVER_RESTARTED"
        assert orphan_after.pause_context.get("interrupted_by_restart") is True

        active_after = ctrl.store.get_run(run_active.run_id)
        assert active_after is not None
        assert active_after.status == "RUNNING"
    finally:
        live_lock.release()
