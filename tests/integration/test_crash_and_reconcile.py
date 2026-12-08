"""Crash injection, idempotent resume, HITL draft preservation, and manual rescue tests."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from agentforge.control.controller import WorkflowController
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.reconciler import Reconciler
from agentforge.kernel.store import StepStateRecord, utc_now_iso
from tests.integration.helpers import (
    create_run,
    init_sample_git_repo,
    mock_workflow,
    sample_order_source,
)
from tests.mocks.mock_adapter import (
    MockResponse,
    clean_review,
    plan_response,
    planned_task,
    triage_response,
)


class SimulatedCrashError(RuntimeError):
    pass


async def test_crash_after_squash_commit_before_sqlite_update_two_resumes_idempotent(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path)
    task1_calls = 0

    def _handler(d):
        nonlocal task1_calls
        if d.step_key == "S2-Plan":
            return plan_response(planned_task("TASK-001", "src/helper.py"))
        if d.step_key == "S2-Task:TASK-001":
            task1_calls += 1
            return MockResponse(files_to_write={"src/helper.py": "def helper(): return 1\n"})
        return MockResponse()

    crashed_once = False

    def _crash_hook(step_key: str, commit_sha: str) -> None:
        nonlocal crashed_once
        if step_key == "S2-Task:TASK-001" and not crashed_once:
            crashed_once = True
            raise SimulatedCrashError("Simulated crash after git commit, before SQLite update")

    ctrl = mock_workflow(repo, _handler, post_merge_commit_hook=_crash_hook)
    run = create_run(ctrl, "manual", "crash-p02", include_stage3=False)

    with pytest.raises(SimulatedCrashError):
        await ctrl.execute_run(run.run_id)

    step_before = ctrl.store.get_step(run.run_id, 1, "S2-Task:TASK-001")
    assert step_before is not None and step_before.status == "MERGING" and step_before.pending_merge_id

    ctrl.post_merge_commit_hook = None
    for _ in range(2):
        assert (await ctrl.resume(run.run_id, background=False)).status == "COMPLETED"

    assert task1_calls == 1
    git = GitManager(repo)
    commits = git.list_commits(f"{run.base_commit_sha}..HEAD", git.integration_dir(run.run_slug))
    assert sum(c.trailers.get("AgentForge-Commit-Kind") == "task-squash" for c in commits) == 1


def test_second_cycle_crash_does_not_falsely_match_first_cycle_commit(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path)
    ctrl = WorkflowController(repo_root=repo)
    run = create_run(ctrl, "manual", "cycle-match")
    git = GitManager(repo)
    integ_dir = git.integration_dir(run.run_slug)

    (integ_dir / "src" / "c1.py").write_text("C1 = 1\n", encoding="utf-8")
    c1_sha = git.commit_all(
        integ_dir,
        subject="feat(af): cycle 1",
        trailers={
            "AgentForge-Run": run.run_id,
            "AgentForge-Cycle": "1",
            "AgentForge-Merge-Id": "mrg_cycle1",
            "AgentForge-Commit-Kind": "task-squash",
        },
    )
    ctrl.store.upsert_step(
        StepStateRecord(
            run_id=run.run_id,
            cycle=1,
            step_key="S2-Task:TASK-001",
            stage="stage2",
            status="COMPLETED",
            commit_sha=c1_sha,
            updated_at=utc_now_iso(),
        )
    )

    run = ctrl.store.update_run(run.run_id, status="RUNNING", current_cycle=2)
    ctrl.store.upsert_step(
        StepStateRecord(
            run_id=run.run_id,
            cycle=2,
            step_key="S2-Task:TASK-001",
            stage="stage2",
            status="MERGING",
            pending_merge_id="mrg_cycle2",
            updated_at=utc_now_iso(),
        )
    )

    report = Reconciler(ctrl.store, git).reconcile(run)
    assert report.action == "proceed" and "S2-Task:TASK-001" in report.rerun_steps
    c2_step = ctrl.store.get_step(run.run_id, 2, "S2-Task:TASK-001")
    assert c2_step is not None and c2_step.status == "PENDING" and c2_step.commit_sha is None


async def test_hitl_draft_preserved_across_two_resumes_and_plan_gate_blocks_edited_cycle(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path)

    def _handler(d):
        if d.step_key == "S2-Plan":
            return plan_response(
                planned_task("TASK-001", "src/s1.py"),
                planned_task("TASK-002", "src/s2.py", depends_on=("TASK-001",)),
            )
        if d.step_key == "S2-Task:TASK-001":
            return MockResponse(files_to_write={"src/s1.py": "S1 = 1\n"})
        if d.step_key == "S2-Task:TASK-002":
            return MockResponse(files_to_write={"src/s2.py": "S2 = 2\n"})
        return MockResponse()

    ctrl = mock_workflow(repo, _handler)
    run = create_run(ctrl, "manual", "hitl-draft", hitl_mode="standard", include_stage3=False)
    paused = await ctrl.execute_run(run.run_id)
    assert paused.status == "PAUSED_HITL" and paused.current_step == "S2-PlanGate"

    data = yaml.safe_load(ctrl.get_artifact(run.run_id, "impl/tasks.yaml").content)
    data["summary"] = "User draft with cycle"
    data["tasks"][0]["depends_on"] = ["TASK-002"]
    put_res = ctrl.put_artifact(run.run_id, "impl/tasks.yaml", yaml.safe_dump(data, sort_keys=False))
    assert any("cycle" in e.lower() for e in put_res.validation_errors)

    for _ in range(2):
        assert (await ctrl.resume(run.run_id, background=False)).status == "PAUSED_HITL"
        assert "User draft with cycle" in ctrl.get_artifact(run.run_id, "impl/tasks.yaml").content

    bad_approve = await ctrl.approve(run.run_id, background=False)
    assert bad_approve.ok is False and bad_approve.status == "PAUSED_HITL"
    assert any("cycle" in e.lower() for e in bad_approve.validation_errors)

    data["tasks"][0]["depends_on"] = []
    data["summary"] = "User valid draft"
    ctrl.put_artifact(run.run_id, "impl/tasks.yaml", yaml.safe_dump(data, sort_keys=False))
    good_approve = await ctrl.approve(run.run_id, background=False)
    assert good_approve.ok is True and good_approve.status == "COMPLETED"


async def test_manual_rescue_invalid_commit_reverified_and_fails_then_valid_commit_passes(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path)
    git = GitManager(repo)

    def _handler(d):
        if d.step_key == "S3-CR":
            return clean_review()
        if d.step_key.startswith("S3-Triage"):
            return triage_response("ENVIRONMENT_FAILURE", "Need manual fix")
        return MockResponse()

    ctrl = mock_workflow(repo, _handler)
    run = create_run(ctrl, "verify", "manual-rescue")
    integ_dir = git.integration_dir(run.run_slug)
    order_file = integ_dir / "src" / "orders.py"

    order_file.write_text(sample_order_source("broken"), encoding="utf-8")
    git.commit_all(integ_dir, subject="wip: broken implementation")
    ctrl.store.update_run(run.run_id, cross_stage_rollbacks=1)

    esc = await ctrl.execute_run(run.run_id)
    assert esc.status == "ESCALATED" and esc.cross_stage_rollbacks == 1

    # Invalid manual rescue commit still fails re-verification and preserves cross_stage_rollbacks
    order_file.write_text(sample_order_source("still_broken"), encoding="utf-8")
    git.commit_all(integ_dir, subject="manual: still broken")
    assert (await ctrl.resume(run.run_id, background=False)).status == "ESCALATED"
    after_bad = ctrl.store.get_run(run.run_id)
    assert after_bad is not None and after_bad.cross_stage_rollbacks == 1
    step_bad = ctrl.store.get_step(run.run_id, after_bad.current_cycle, "S3-AutoTests")
    assert step_bad is not None and step_bad.status == "FAILED"

    # Valid manual rescue commit re-verifies and completes
    order_file.write_text(sample_order_source(), encoding="utf-8")
    git.commit_all(integ_dir, subject="manual: real fix")
    assert (await ctrl.resume(run.run_id, background=False)).status == "COMPLETED"
    after_good = ctrl.store.get_run(run.run_id)
    assert after_good is not None and after_good.cross_stage_rollbacks == 1


def test_escalated_conflict_uncommitted_edit_protected_then_committed_reverified_and_merged(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path)
    git = GitManager(repo)
    ctrl = WorkflowController(repo_root=repo)
    run = create_run(ctrl, "manual", "conflict-rescue", include_stage3=False)
    integ_dir = git.integration_dir(run.run_slug)

    _, task_wt = git.create_task_worktree(run.run_slug, "TASK-001", from_sha=run.base_commit_sha)
    (integ_dir / "src" / "orders.py").write_text("V = 1\n", encoding="utf-8")
    integ_head = git.commit_all(integ_dir, subject="feat(af): upstream change")
    (task_wt / "src" / "orders.py").write_text("V = 2\n", encoding="utf-8")
    git.commit_all(task_wt, subject="wip: task1")
    git.start_task_side_conflict_merge(task_wt, integ_head)

    ctrl.store.update_run(
        run.run_id,
        status="ESCALATED",
        pause_reason="ESCALATED_CONFLICT",
        pause_context={"task_id": "TASK-001", "step_key": "S2-Task:TASK-001", "worktree_path": str(task_wt)},
        paused_head_sha=integ_head,
    )

    rec1 = Reconciler(ctrl.store, git).reconcile(ctrl.store.get_run(run.run_id))  # type: ignore[arg-type]
    assert rec1.action == "pause_uncommitted_manual_edits" and task_wt.exists()

    (task_wt / "src" / "orders.py").write_text("V = 3\n", encoding="utf-8")
    git.commit_all(task_wt, subject="manual: resolve conflict")
    rec2 = Reconciler(ctrl.store, git).reconcile(ctrl.store.get_run(run.run_id))  # type: ignore[arg-type]
    assert rec2.action == "reverify_conflict_resolved"
    st = ctrl.store.get_step(run.run_id, 1, "S2-Task:TASK-001")
    assert st is not None and st.status == "PENDING_REVERIFY"
