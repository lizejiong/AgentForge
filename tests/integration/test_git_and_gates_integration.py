"""Integration tests for Git worktrees, workflow gates, and the runs API."""

from __future__ import annotations

from pathlib import Path

import pytest

from agentforge.config.loader import load_config, save_config
from agentforge.contracts.verify import AcceptanceReportArtifact
from agentforge.kernel.gates import check_report_validity
from agentforge.kernel.git_manager import GitManager, MergeConflictError
from agentforge.server.app import create_app
from tests.integration.helpers import (
    api_client,
    create_run,
    init_sample_git_repo,
    mock_workflow,
    read_run_artifact,
    sample_order_source,
)
from tests.mocks.mock_adapter import (
    MockResponse,
    clean_review,
    passing_audit,
    plan_response,
    planned_task,
)


async def test_wave_first_completed_first_merged_keeps_succeeded_task_and_blocks_next_wave(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path)
    started_tasks: list[str] = []

    def _handler(d):
        if d.step_key == "S2-Plan":
            return plan_response(
                planned_task("TASK-001", "src/a.py"),
                planned_task("TASK-002", "src/orders.py", ac_refs=("AC-002",)),
                planned_task("TASK-003", "src/c.py", ac_refs=("AC-001", "AC-002"), depends_on=("TASK-001", "TASK-002")),
                ac_ids=("AC-001", "AC-002"),
            )
        if d.step_key == "S2-Task:TASK-001":
            started_tasks.append("TASK-001")
            return MockResponse(files_to_write={"src/a.py": "VALUE_A = 42\n"})
        if d.step_key == "S2-Task:TASK-002":
            started_tasks.append("TASK-002")
            return MockResponse(files_to_write={"src/orders.py": sample_order_source("unpaid")})
        if d.step_key == "S2-Task:TASK-003":
            started_tasks.append("TASK-003")
            return MockResponse(files_to_write={"src/c.py": "VALUE_C = 1\n"})
        return MockResponse()

    ctrl = mock_workflow(repo, _handler)
    run = create_run(ctrl, "manual", "wave-partial", manual_spec_text="# Spec\nBuild A, B, C")
    final = await ctrl.execute_run(run.run_id)
    assert final.status == "ESCALATED"
    assert "TASK-001" in started_tasks and "TASK-002" in started_tasks and "TASK-003" not in started_tasks

    integ_dir = GitManager(repo).integration_dir(run.run_slug)
    assert "VALUE_A = 42" in (integ_dir / "src" / "a.py").read_text(encoding="utf-8")


def test_task_side_conflict_resolution_and_no_leftover_squash_msg(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path)
    git = GitManager(repo)
    _, base_sha = git.ensure_valid_non_empty_repo()
    _, integ_dir = git.create_integration_worktree("conflict-run", base_sha)
    task_branch, task_wt = git.create_task_worktree("conflict-run", "TASK-002", from_sha=base_sha)

    (integ_dir / "src" / "orders.py").write_text("VERSION = 'from_integration'\n", encoding="utf-8")
    integ_head = git.commit_all(integ_dir, subject="feat(af): task1")
    (task_wt / "src" / "orders.py").write_text("VERSION = 'from_task2'\n", encoding="utf-8")
    git.commit_all(task_wt, subject="wip: task2")

    with pytest.raises(MergeConflictError):
        git.squash_merge_to_integration(
            integration_dir=integ_dir,
            task_branch=task_branch,
            subject="feat(af): task2",
            trailers={"AgentForge-Run": "r1", "AgentForge-Merge-Id": "m1"},
        )
    assert git.is_clean(integ_dir) and not (git._git_dir_of(integ_dir) / "SQUASH_MSG").exists()

    assert git.start_task_side_conflict_merge(task_wt, integ_head) is False
    (task_wt / "src" / "orders.py").write_text("VERSION = 'merged_both'\n", encoding="utf-8")
    git.commit_all(task_wt, subject="merge: resolve conflict")

    sha = git.squash_merge_to_integration(
        integration_dir=integ_dir,
        task_branch=task_branch,
        subject="feat(af): task2 resolved",
        trailers={"AgentForge-Run": "r1", "AgentForge-Merge-Id": "m1"},
    )
    assert sha and "merged_both" in (integ_dir / "src" / "orders.py").read_text(encoding="utf-8")
    assert not (git._git_dir_of(integ_dir) / "SQUASH_MSG").exists()


def test_readonly_two_layer_verification_and_report_archive_double_check(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path)
    git = GitManager(repo)
    orig_branch, base_sha = git.ensure_valid_non_empty_repo()
    _, integ_dir = git.create_integration_worktree("ro-run", base_sha)

    # Layer 1: dirty read-only temp worktree fails and is cleaned up
    ro_wt = git.create_readonly_worktree("ro-run", "S3-CR", 1, base_sha)
    before = git.capture_main_repo_snapshot(orig_branch)
    (ro_wt / "hacked.txt").write_text("dirty", encoding="utf-8")
    chk1 = git.verify_readonly_and_cleanup(ro_wt, base_sha, integ_dir, base_sha, before)
    assert not chk1.layer1_ok and "hacked.txt" in chk1.temp_dirty_files and not ro_wt.exists()

    # Layer 2: main repo mutation detected
    ro_wt2 = git.create_readonly_worktree("ro-run", "S3-CR", 2, base_sha)
    before2 = git.capture_main_repo_snapshot(orig_branch)
    (repo / "user_note.txt").write_text("local edit", encoding="utf-8")
    chk2 = git.verify_readonly_and_cleanup(ro_wt2, base_sha, integ_dir, base_sha, before2)
    assert chk2.layer1_ok and not chk2.layer2_ok and "user_note.txt" in chk2.main_repo_changes

    # Report archive whitelist check: allowed report vs tampered verification-rules.yaml
    verified_sha = git.get_head_sha(integ_dir)
    verify_dir = integ_dir / ".agentforge" / "runs" / "ro-run" / "verify"
    verify_dir.mkdir(parents=True, exist_ok=True)
    (verify_dir / "delivery-summary.md").write_text("# Summary\n", encoding="utf-8")
    git.commit_all(
        integ_dir,
        subject="docs(af): archive report",
        trailers={"AgentForge-Commit-Kind": "report-archive"},
        paths=[".agentforge/runs/ro-run/verify/delivery-summary.md"],
    )
    assert check_report_validity(git, integ_dir, "ro-run", verified_sha)[0] is True

    (verify_dir / "verification-rules.yaml").write_text("tampered: true\n", encoding="utf-8")
    git.commit_all(
        integ_dir,
        subject="docs(af): archive report + rules",
        trailers={"AgentForge-Commit-Kind": "report-archive"},
        paths=[".agentforge/runs/ro-run/verify/verification-rules.yaml"],
    )
    valid2, detail2 = check_report_validity(git, integ_dir, "ro-run", verified_sha)
    assert valid2 is False and "stale" in detail2 and "verification-rules.yaml" in detail2


async def test_requirement_pipeline_api_and_missing_test_evidence(tmp_path: Path) -> None:
    from agentforge.control.models import FrozenRunSpec, RunRequest

    repo = init_sample_git_repo(tmp_path)
    base_sha = GitManager(repo).get_head_sha(repo)

    def _handler(d):
        if d.step_key == "S2-Plan":
            return plan_response(planned_task("TASK-001", "src/orders.py"))
        if d.step_key == "S2-Task:TASK-001":
            return MockResponse(
                files_to_write={"src/orders.py": sample_order_source() + "\ndef refund_order(o: dict) -> dict:\n    return {**o, 'status': 'refunded'}\n"}
            )
        if d.step_key == "S3-CR":
            return clean_review()
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse(
                files_to_write={
                    "tests/test_refund.py": (
                        "from src.orders import create_order, refund_order\n\n"
                        "def test_refund_paid_order():\n    assert refund_order(create_order(100))['status'] == 'refunded'\n"
                    )
                }
            )
        if d.step_key == "S3-Audit":
            return passing_audit("test_refund_paid_order")
        return MockResponse()

    ctrl = mock_workflow(repo, _handler)
    frozen = FrozenRunSpec(
        requirement_id="req_test_001",
        version=1,
        run_id="run_refund_req",
        base_ref="HEAD",
        base_commit_sha=base_sha,
        prd="# 退款功能 PRD\n\n- REQ-001: 支持订单退款\n- AC-001: 已支付订单可退款并返回 refunded\n",
        td="# 退款功能技术设计\n\n在 `src/orders.py` 新增 `refund_order`。\n",
        context="# 上下文\n单仓退款需求\n",
        provenance='{"requirement_id": "req_test_001"}\n',
        required_acs=["AC-001"],
    )
    run_req = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            hitl_mode="auto",
            requirement_text="支持订单退款",
        ),
        frozen=frozen,
    )
    assert (await ctrl.execute_run(run_req.run_id)).status == "COMPLETED"
    assert ctrl.get_status(run_req.run_id).report_valid is True

    acc = read_run_artifact(ctrl, run_req.run_id, "verify/acceptance-report.yaml", AcceptanceReportArtifact)
    assert acc.passed is True and "基于冻结需求规格" in acc.check_scope_line and "通过：本仓已验收" in acc.result_line
    assert acc.verdicts[0].status == "Verified"

    app = create_app(ctrl, port=8765, session_token="secret-csrf-token")
    async with api_client(app) as anon, api_client(app, "secret-csrf-token") as authed:
        assert (await anon.get("/api/doctor")).status_code == 200
        assert (await anon.get(f"/api/runs/{run_req.run_id}")).status_code == 200
        all_diff = (await anon.get(f"/api/runs/{run_req.run_id}/diff")).json()
        prod_diff = (await anon.get(f"/api/runs/{run_req.run_id}/diff?include_run_artifacts=false")).json()
        assert any(p.startswith(".agentforge/runs/") for p in all_diff["changed_files"])
        assert "src/orders.py" in prod_diff["changed_files"]
        assert all(not p.startswith(".agentforge/runs/") for p in prod_diff["changed_files"])
        assert "\ndiff --git a/.agentforge/runs/" not in "\n" + prod_diff["unified_diff"]

        # CSRF, Origin, path traversal, and frozen artifact guards
        assert (await anon.post(f"/api/runs/{run_req.run_id}/cancel")).status_code == 403
        assert (await authed.post(f"/api/runs/{run_req.run_id}/cancel", headers={"Origin": "https://evil.example.com"})).status_code == 403
        assert (await anon.get(f"/api/runs/{run_req.run_id}/artifacts/..%2F..%2F..%2Fetc%2Fpasswd")).status_code in (403, 404)
        assert (await authed.put(f"/api/runs/{run_req.run_id}/artifacts/spec/prd.md", json={"content": "hacked"})).status_code == 403

    # Reverify with raw_output command (no test case evidence) -> Unverifiable & ESCALATED
    config = load_config(repo)
    config.project.test = ["python", "-c", "print('ALL OK')"]
    save_config(repo, config)
    assert (await ctrl.reverify_run(run_req.run_id)).status == "ESCALATED"
    raw_acc = read_run_artifact(ctrl, run_req.run_id, "verify/acceptance-report.yaml", AcceptanceReportArtifact)
    assert raw_acc.passed is False and raw_acc.verdicts[0].status == "Unverifiable"
    assert "测试命令通过" in raw_acc.result_line
    assert raw_acc.config_guidance is not None and ".agentforge/config.yaml" in raw_acc.config_guidance
