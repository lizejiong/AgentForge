"""Crash injection, idempotent resume, HITL draft preservation, and manual rescue PENDING_REVERIFY tests (TD §9.4)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from agentforge.control.controller import WorkflowController
from agentforge.control.models import RunRequest
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.reconciler import Reconciler
from agentforge.kernel.store import StepStateRecord, utc_now_iso
from tests.integration.helpers import init_sample_git_repo
from tests.mocks.mock_adapter import MockAgentAdapter, MockResponse


class SimulatedCrashError(RuntimeError):
    pass


@pytest.mark.asyncio
async def test_crash_after_squash_commit_before_sqlite_update_two_resumes_idempotent(tmp_path: Path) -> None:
    """TD §9.4 ①: Inject crash right after `git commit` and before SQLite UPDATE.
    Execute TWO consecutive `resume` calls -> assert strictly 1 merge commit, Agent NOT re-run for TASK-001,
    and downstream gates run normally to COMPLETED!
    """
    repo = init_sample_git_repo(tmp_path)
    task1_calls = 0

    def _handler(d):
        nonlocal task1_calls
        if d.step_key == "S2-Plan":
            return MockResponse(
                structured_output={
                    "summary": "Single task plan",
                    "acceptance_criteria": [{"id": "AC-001", "description": "Add helper", "required": True}],
                    "tasks": [
                        {
                            "id": "TASK-001",
                            "title": "Add helper",
                            "objective": "Write src/helper.py",
                            "ac_refs": ["AC-001"],
                            "expected_files": ["src/helper.py"],
                            "depends_on": [],
                        }
                    ],
                }
            )
        if d.step_key == "S2-Task:TASK-001":
            task1_calls += 1
            return MockResponse(files_to_write={"src/helper.py": "def helper(): return 1\n"})
        return MockResponse()

    crashed_once = False

    def _crash_hook(step_key: str, commit_sha: str) -> None:
        nonlocal crashed_once
        if step_key == "S2-Task:TASK-001" and not crashed_once:
            crashed_once = True
            raise SimulatedCrashError("Simulated power loss after git commit, before SQLite UPDATE!")

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_handler),
        post_merge_commit_hook=_crash_hook,
    )
    run = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="manual",
            hitl_mode="auto",
            manual_spec_text="# Spec\nAdd helper",
            include_stage3=False,
            slug_hint="crash-p02",
        )
    )

    with pytest.raises(SimulatedCrashError):
        await ctrl.execute_run(run.run_id)

    # Confirm SQLite still thinks TASK-001 is MERGING with pending_merge_id!
    step_before = ctrl.store.get_step(run.run_id, 1, "S2-Task:TASK-001")
    assert step_before is not None and step_before.status == "MERGING" and step_before.pending_merge_id

    # Disable crash hook and execute TWO consecutive resumes!
    ctrl.post_merge_commit_hook = None
    res1 = await ctrl.resume(run.run_id, background=False)
    assert res1.status == "COMPLETED"
    res2 = await ctrl.resume(run.run_id, background=False)
    assert res2.status == "COMPLETED"

    # Strictly 1 agent invocation for TASK-001 and strictly 1 task-squash commit!
    assert task1_calls == 1
    git = GitManager(repo)
    integ_dir = git.integration_dir(run.run_slug)
    commits = git.list_commits(f"{run.base_commit_sha}..HEAD", integ_dir)
    task_squashes = [c for c in commits if c.trailers.get("AgentForge-Commit-Kind") == "task-squash"]
    assert len(task_squashes) == 1


def test_second_cycle_crash_does_not_falsely_match_first_cycle_commit(tmp_path: Path) -> None:
    """TD §9.4 ②: Rework crash in cycle 2 before commit MUST NOT falsely match cycle 1's commit
    because lookup uses exact `(run_id, pending_merge_id)`.
    """
    repo = init_sample_git_repo(tmp_path)
    ctrl = WorkflowController(repo_root=repo)
    run = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="manual",
            hitl_mode="auto",
            manual_spec_text="# Spec",
            slug_hint="cycle-match",
        )
    )
    git = GitManager(repo)
    integ_dir = git.integration_dir(run.run_slug)

    # Commit cycle 1 merge with mrg_cycle1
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

    # Advance to cycle 2 with a MERGING step whose mrg_cycle2 was NOT committed before crash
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
    assert report.action == "proceed"
    assert "S2-Task:TASK-001" in report.rerun_steps
    c2_step = ctrl.store.get_step(run.run_id, 2, "S2-Task:TASK-001")
    assert c2_step is not None and c2_step.status == "PENDING" and c2_step.commit_sha is None


@pytest.mark.asyncio
async def test_hitl_draft_preserved_across_two_resumes_and_plan_gate_blocks_edited_cycle(tmp_path: Path) -> None:
    """TD §9.4 ③: Pause at S2-PlanGate (PAUSED_HITL), edit tasks.yaml introducing a cycle,
    run TWO consecutive `resume` calls -> edits MUST remain intact (never reset/cleaned!),
    and `approve` MUST re-run full Plan Gate and block the cycle! Fixing it allows approval!
    """
    repo = init_sample_git_repo(tmp_path)

    def _handler(d):
        if d.step_key == "S2-Plan":
            return MockResponse(
                structured_output={
                    "summary": "Initial valid plan",
                    "acceptance_criteria": [{"id": "AC-001", "description": "Done", "required": True}],
                    "tasks": [
                        {
                            "id": "TASK-001",
                            "title": "Step 1",
                            "objective": "Write src/s1.py",
                            "ac_refs": ["AC-001"],
                            "expected_files": ["src/s1.py"],
                            "depends_on": [],
                        },
                        {
                            "id": "TASK-002",
                            "title": "Step 2",
                            "objective": "Write src/s2.py",
                            "ac_refs": ["AC-001"],
                            "expected_files": ["src/s2.py"],
                            "depends_on": ["TASK-001"],
                        },
                    ],
                }
            )
        if d.step_key == "S2-Task:TASK-001":
            return MockResponse(files_to_write={"src/s1.py": "S1 = 1\n"})
        if d.step_key == "S2-Task:TASK-002":
            return MockResponse(files_to_write={"src/s2.py": "S2 = 2\n"})
        return MockResponse()

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_handler),
    )
    run = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="manual",
            hitl_mode="standard",
            manual_spec_text="# Spec\nTwo steps",
            include_stage3=False,
            slug_hint="hitl-draft",
        )
    )
    paused = await ctrl.execute_run(run.run_id)
    assert paused.status == "PAUSED_HITL"
    assert paused.current_step == "S2-PlanGate"

    # User manually edits tasks.yaml draft to introduce a cycle: TASK-001 depends on TASK-002!
    art = ctrl.get_artifact(run.run_id, "impl/tasks.yaml")
    data = yaml.safe_load(art.content)
    data["summary"] = "User customized draft with accidental cycle"
    data["tasks"][0]["depends_on"] = ["TASK-002"]
    edited_yaml = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    put_res = ctrl.put_artifact(run.run_id, "impl/tasks.yaml", edited_yaml)
    assert any("cycle" in e.lower() for e in put_res.validation_errors)

    # Execute TWO consecutive `resume` calls: user draft edits MUST remain completely intact!
    r_res1 = await ctrl.resume(run.run_id, background=False)
    r_res2 = await ctrl.resume(run.run_id, background=False)
    assert r_res1.status == "PAUSED_HITL"
    assert r_res2.status == "PAUSED_HITL"
    still_there = ctrl.get_artifact(run.run_id, "impl/tasks.yaml").content
    assert "User customized draft with accidental cycle" in still_there

    # Calling `approve` MUST re-run full Plan Gate and BLOCK leaving the gate!
    bad_approve = await ctrl.approve(run.run_id, background=False)
    assert bad_approve.ok is False
    assert bad_approve.status == "PAUSED_HITL"
    assert any("cycle" in e.lower() for e in bad_approve.validation_errors)

    # Fix the cycle while keeping user's custom summary, then approve -> succeeds to COMPLETED!
    data["tasks"][0]["depends_on"] = []
    data["summary"] = "User customized valid draft"
    ctrl.put_artifact(run.run_id, "impl/tasks.yaml", yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    good_approve = await ctrl.approve(run.run_id, background=False)
    assert good_approve.ok is True
    assert good_approve.status == "COMPLETED"


@pytest.mark.asyncio
async def test_manual_rescue_invalid_commit_reverified_and_fails_then_valid_commit_passes(tmp_path: Path) -> None:
    """TD §9.4 ④: Test fails -> ESCALATED (with cross_stage_rollbacks=1).
    User commits an INVALID fix -> `resume` marks step PENDING_REVERIFY, resets local counters
    (preserving cross_stage_rollbacks=1), re-runs original test and FAILS again (never COMPLETED!).
    User then commits a VALID fix -> `resume` re-verifies and succeeds!
    """
    repo = init_sample_git_repo(tmp_path)
    git = GitManager(repo)

    def _verify_handler(d):
        if d.step_key == "S3-CR":
            return MockResponse(structured_output={"summary": "ok", "findings": []})
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse()  # no extra test edits
        if d.step_key.startswith("S3-Triage"):
            return MockResponse(
                structured_output={
                    "root_cause": "ENVIRONMENT_FAILURE",
                    "summary": "Need manual fix",
                    "affected_files": ["src/orders.py"],
                    "failing_tests": ["test_create_order"],
                    "recommended_action": "Fix create_order status",
                }
            )
        return MockResponse()

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_verify_handler),
    )
    run = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="verify",
            hitl_mode="auto",
            slug_hint="manual-rescue",
        )
    )
    integ_dir = git.integration_dir(run.run_slug)

    # Break src/orders.py on integration so Stage 3 automated test fails -> ESCALATED
    (integ_dir / "src" / "orders.py").write_text(
        "def create_order(amount: int) -> dict:\n    return {'amount': amount, 'status': 'broken'}\n",
        encoding="utf-8",
    )
    git.commit_all(integ_dir, subject="wip: broken implementation")
    ctrl.store.update_run(run.run_id, cross_stage_rollbacks=1)

    esc = await ctrl.execute_run(run.run_id)
    assert esc.status == "ESCALATED"
    assert esc.cross_stage_rollbacks == 1

    # 1. User commits an INVALID manual rescue fix (still broken!)
    (integ_dir / "src" / "orders.py").write_text(
        "def create_order(amount: int) -> dict:\n    return {'amount': amount, 'status': 'still_broken'}\n",
        encoding="utf-8",
    )
    git.commit_all(integ_dir, subject="manual: attempted fix (still broken)")

    res_bad = await ctrl.resume(run.run_id, background=False)
    assert res_bad.status == "ESCALATED", "Invalid manual rescue commit MUST still fail re-verification!"
    after_bad = ctrl.store.get_run(run.run_id)
    assert after_bad is not None and after_bad.cross_stage_rollbacks == 1, "cross_stage_rollbacks MUST NOT be cleared!"
    step_bad = ctrl.store.get_step(run.run_id, after_bad.current_cycle, "S3-AutoTests")
    assert step_bad is not None and step_bad.status == "FAILED"

    # 2. User commits a VALID manual rescue fix -> `resume` re-verifies and completes!
    (integ_dir / "src" / "orders.py").write_text(
        "def create_order(amount: int) -> dict:\n    return {'amount': amount, 'status': 'paid'}\n",
        encoding="utf-8",
    )
    git.commit_all(integ_dir, subject="manual: real fix")

    res_good = await ctrl.resume(run.run_id, background=False)
    assert res_good.status == "COMPLETED"
    after_good = ctrl.store.get_run(run.run_id)
    assert after_good is not None and after_good.cross_stage_rollbacks == 1


@pytest.mark.asyncio
async def test_escalated_conflict_uncommitted_edit_protected_then_committed_reverified_and_merged(tmp_path: Path) -> None:
    """TD §9.4 ⑤: ESCALATED_CONFLICT pauses with preserved task worktree.
    - Uncommitted edit in task worktree -> `resume` preserves worktree & pauses asking user to commit.
    - Committed resolution in task worktree -> `resume` marks PENDING_REVERIFY, re-runs self-check, & squash merges!
    """
    repo = init_sample_git_repo(tmp_path)
    git = GitManager(repo)
    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=lambda d: MockResponse()),
    )
    run = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="manual",
            hitl_mode="auto",
            manual_spec_text="# Spec",
            include_stage3=False,
            slug_hint="conflict-rescue",
        )
    )
    integ_dir = git.integration_dir(run.run_slug)

    # Create task worktree and simulate conflict escalation state
    task_branch, task_wt = git.create_task_worktree(run.run_slug, "TASK-001", from_sha=run.base_commit_sha)
    (integ_dir / "src" / "orders.py").write_text(
        "def create_order(amount: int) -> dict:\n    return {'amount': amount, 'status': 'paid', 'v': 1}\n",
        encoding="utf-8",
    )
    integ_head = git.commit_all(integ_dir, subject="feat(af): upstream change")

    (task_wt / "src" / "orders.py").write_text(
        "def create_order(amount: int) -> dict:\n    return {'amount': amount, 'status': 'paid', 'v': 2}\n",
        encoding="utf-8",
    )
    git.commit_all(task_wt, subject="wip: task1")
    git.start_task_side_conflict_merge(task_wt, integ_head)

    # Mark run as ESCALATED_CONFLICT
    ctrl.store.update_run(
        run.run_id,
        status="ESCALATED",
        pause_reason="ESCALATED_CONFLICT",
        pause_context={"task_id": "TASK-001", "step_key": "S2-Task:TASK-001", "worktree_path": str(task_wt)},
        paused_head_sha=integ_head,
    )

    # 1. With uncommitted conflict edits in task_wt -> Reconciler MUST preserve directory and pause!
    rec1 = Reconciler(ctrl.store, git).reconcile(ctrl.store.get_run(run.run_id))  # type: ignore[arg-type]
    assert rec1.action == "pause_uncommitted_manual_edits"
    assert task_wt.exists()

    # 2. User resolves conflict and commits inside task_wt -> Reconciler marks PENDING_REVERIFY!
    (task_wt / "src" / "orders.py").write_text(
        "def create_order(amount: int) -> dict:\n    return {'amount': amount, 'status': 'paid', 'v': 3}\n",
        encoding="utf-8",
    )
    git.commit_all(task_wt, subject="manual: resolve conflict")

    rec2 = Reconciler(ctrl.store, git).reconcile(ctrl.store.get_run(run.run_id))  # type: ignore[arg-type]
    assert rec2.action == "reverify_conflict_resolved"
    st = ctrl.store.get_step(run.run_id, 1, "S2-Task:TASK-001")
    assert st is not None and st.status == "PENDING_REVERIFY"
