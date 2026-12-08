"""Real Git repo + Control Plane + FastAPI integration tests (TD §9.3 ③-⑥ & three entry modes)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from agentforge.contracts.verify import AcceptanceReportArtifact
from agentforge.control.controller import WorkflowController
from agentforge.control.models import RunRequest
from agentforge.kernel.gates import check_report_validity
from agentforge.kernel.git_manager import GitManager, MergeConflictError
from agentforge.server.app import create_app
from tests.integration.helpers import init_sample_git_repo
from tests.mocks.mock_adapter import MockAgentAdapter, MockResponse


@pytest.mark.asyncio
async def test_wave_first_completed_first_merged_keeps_succeeded_task_and_blocks_next_wave(tmp_path: Path) -> None:
    """TD §9.3 ④: In Wave 1, TASK-001 succeeds & merges while TASK-002 fails.
    Assert TASK-001 code is KEPT in integration, Wave 2 TASK-003 NEVER starts, and run ESCALATES.
    """
    repo = init_sample_git_repo(tmp_path)
    started_tasks: list[str] = []

    def _handler(d):
        if d.step_key == "S2-Plan":
            return MockResponse(
                structured_output={
                    "summary": "2-wave plan",
                    "acceptance_criteria": [
                        {"id": "AC-001", "description": "Feature A", "required": True},
                        {"id": "AC-002", "description": "Feature B", "required": True},
                    ],
                    "tasks": [
                        {
                            "id": "TASK-001",
                            "title": "Add module A",
                            "objective": "Write src/a.py",
                            "ac_refs": ["AC-001"],
                            "expected_files": ["src/a.py"],
                            "depends_on": [],
                        },
                        {
                            "id": "TASK-002",
                            "title": "Change order creation (fails repository tests)",
                            "objective": "Change the initial order status in src/orders.py",
                            "ac_refs": ["AC-002"],
                            "expected_files": ["src/orders.py"],
                            "depends_on": [],
                        },
                        {
                            "id": "TASK-003",
                            "title": "Wave 2 combine",
                            "objective": "Combine A and B",
                            "ac_refs": ["AC-001", "AC-002"],
                            "expected_files": ["src/c.py"],
                            "depends_on": ["TASK-001", "TASK-002"],
                        },
                    ],
                }
            )
        if d.step_key == "S2-Task:TASK-001":
            started_tasks.append("TASK-001")
            return MockResponse(files_to_write={"src/a.py": "VALUE_A = 42\n"})
        if d.step_key == "S2-Task:TASK-002":
            started_tasks.append("TASK-002")
            return MockResponse(files_to_write={
                "src/orders.py": "def create_order(amount):\n    return {'amount': amount, 'status': 'unpaid'}\n",
            })
        if d.step_key == "S2-Task:TASK-003":
            started_tasks.append("TASK-003")
            return MockResponse(files_to_write={"src/c.py": "VALUE_C = 1\n"})
        return MockResponse(text_output="# Context\n===QUESTIONS_JSON===\n{\"questions\": []}")

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_handler),
    )
    run = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="manual",
            hitl_mode="auto",
            manual_spec_text="# Spec\nBuild A, B, C",
        )
    )
    final = await ctrl.execute_run(run.run_id)
    assert final.status == "ESCALATED"
    assert "TASK-001" in started_tasks
    assert "TASK-002" in started_tasks
    assert "TASK-003" not in started_tasks, "Wave 2 MUST NOT start when Wave 1 has a failure!"

    # TASK-001's merged work MUST be retained in integration worktree!
    integ_dir = GitManager(repo).integration_dir(run.run_slug)
    assert (integ_dir / "src" / "a.py").is_file()
    assert "VALUE_A = 42" in (integ_dir / "src" / "a.py").read_text(encoding="utf-8")


def test_task_side_conflict_resolution_and_no_leftover_squash_msg(tmp_path: Path) -> None:
    """TD §9.3 ③: Simulate integration conflict -> integration cleanly rolled back (no SQUASH_MSG) ->
    conflict resolved inside task worktree -> clean squash merge succeeds!
    """
    repo = init_sample_git_repo(tmp_path)
    git = GitManager(repo)
    _, base_sha = git.ensure_valid_non_empty_repo()
    _, integ_dir = git.create_integration_worktree("conflict-run", base_sha)

    # Create task worktree before integration advances
    task_branch, task_wt = git.create_task_worktree("conflict-run", "TASK-002", from_sha=base_sha)

    # Advance integration on src/orders.py
    (integ_dir / "src" / "orders.py").write_text("VERSION = 'from_integration'\n", encoding="utf-8")
    integ_head = git.commit_all(integ_dir, subject="feat(af): task1")

    # Modify same line in task_wt
    (task_wt / "src" / "orders.py").write_text("VERSION = 'from_task2'\n", encoding="utf-8")
    git.commit_all(task_wt, subject="wip: task2")

    # Attempting squash merge MUST raise MergeConflictError and leave integration clean with NO SQUASH_MSG
    with pytest.raises(MergeConflictError):
        git.squash_merge_to_integration(
            integration_dir=integ_dir,
            task_branch=task_branch,
            subject="feat(af): task2",
            trailers={"AgentForge-Run": "r1", "AgentForge-Merge-Id": "m1"},
        )
    assert git.is_clean(integ_dir)
    assert not (git._git_dir_of(integ_dir) / "SQUASH_MSG").exists()

    # Resolve conflict INSIDE task worktree
    clean = git.start_task_side_conflict_merge(task_wt, integ_head)
    assert clean is False
    (task_wt / "src" / "orders.py").write_text("VERSION = 'merged_both'\n", encoding="utf-8")
    git.commit_all(task_wt, subject="merge: resolve conflict in task worktree")

    # Now squash merge into integration succeeds cleanly with zero leftover SQUASH_MSG!
    sha = git.squash_merge_to_integration(
        integration_dir=integ_dir,
        task_branch=task_branch,
        subject="feat(af): task2 resolved",
        trailers={"AgentForge-Run": "r1", "AgentForge-Merge-Id": "m1"},
    )
    assert sha
    assert "merged_both" in (integ_dir / "src" / "orders.py").read_text(encoding="utf-8")
    assert not (git._git_dir_of(integ_dir) / "SQUASH_MSG").exists()


def test_readonly_two_layer_verification_and_report_archive_double_check(tmp_path: Path) -> None:
    """TD §9.3 ⑤ & ⑥:
    - Dirty read-only temp worktree -> Layer 1 hard failure.
    - Main repo edited during read-only step -> Layer 2 reports changed file.
    - Report archive double-check: valid on whitelist, stale if verification-rules.yaml is touched!
    """
    repo = init_sample_git_repo(tmp_path)
    git = GitManager(repo)
    orig_branch, base_sha = git.ensure_valid_non_empty_repo()
    _, integ_dir = git.create_integration_worktree("ro-run", base_sha)

    # Layer 1 failure: temp worktree becomes dirty
    ro_wt = git.create_readonly_worktree("ro-run", "S3-CR", 1, base_sha)
    before = git.capture_main_repo_snapshot(orig_branch)
    (ro_wt / "hacked.txt").write_text("dirty", encoding="utf-8")
    chk1 = git.verify_readonly_and_cleanup(ro_wt, base_sha, integ_dir, base_sha, before)
    assert not chk1.layer1_ok
    assert "hacked.txt" in chk1.temp_dirty_files
    assert not ro_wt.exists()

    # Layer 2 detection: user modifies main repo during read-only step
    ro_wt2 = git.create_readonly_worktree("ro-run", "S3-CR", 2, base_sha)
    before2 = git.capture_main_repo_snapshot(orig_branch)
    (repo / "user_note.txt").write_text("my local edit", encoding="utf-8")
    chk2 = git.verify_readonly_and_cleanup(ro_wt2, base_sha, integ_dir, base_sha, before2)
    assert chk2.layer1_ok
    assert not chk2.layer2_ok
    assert "user_note.txt" in chk2.main_repo_changes

    # Report archive double-check (TD §9.3 ⑥)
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
    valid, _ = check_report_validity(git, integ_dir, "ro-run", verified_sha)
    assert valid is True

    # Sneak verification-rules.yaml into a report-archive commit -> MUST become stale!
    (verify_dir / "verification-rules.yaml").write_text("tampered: true\n", encoding="utf-8")
    git.commit_all(
        integ_dir,
        subject="docs(af): archive report + rules",
        trailers={"AgentForge-Commit-Kind": "report-archive"},
        paths=[".agentforge/runs/ro-run/verify/verification-rules.yaml"],
    )
    valid2, detail2 = check_report_validity(git, integ_dir, "ro-run", verified_sha)
    assert valid2 is False
    assert "stale" in detail2 and "verification-rules.yaml" in detail2


@pytest.mark.asyncio
async def test_full_standard_lite_verify_pipelines_and_raw_output_block_and_fastapi_security(tmp_path: Path) -> None:
    """End-to-end test covering:
    1. Standard full pipeline (Stage 1 -> 2 -> 3) with exact two-line homepage.
    2. Independent `verify` mode two-line homepage ("未检查需求覆盖").
    3. `raw_output` test command passing (exit 0) but blocking required AC with Unverifiable + config guidance.
    4. FastAPI REST + CSRF (Origin & X-AF-Token) + path traversal & frozen artifact rejection.
    """
    repo = init_sample_git_repo(tmp_path)

    def _full_handler(d):
        if d.step_key == "S1-ReqContext":
            return MockResponse(text_output="# Repo Context\nPython repo.\n===QUESTIONS_JSON===\n{\"questions\": []}")
        if d.step_key == "S1-PRD":
            return MockResponse(
                text_output="# 退款功能 PRD\n## 需求\n- REQ-001: 支持订单退款\n## 验收标准\n- AC-001: 已支付订单可退款并返回 refunded 状态\n"
            )
        if d.step_key == "S1-TD":
            return MockResponse(
                text_output="# 退款功能 TD\n## 方案\n在 `src/orders.py` 新增 `refund_order` 函数，满足 AC-001。\n"
            )
        if d.step_key.startswith("S1-TD-Verify"):
            return MockResponse(
                structured_output={
                    "passed": True,
                    "summary": "TD 核验通过",
                    "checked_paths": ["src/orders.py"],
                    "missing_paths": [],
                    "uncovered_acs": [],
                    "issues": [],
                }
            )
        if d.step_key == "S2-Plan":
            return MockResponse(
                structured_output={
                    "summary": "实现退款功能",
                    "acceptance_criteria": [{"id": "AC-001", "description": "已支付订单可退款", "required": True}],
                    "tasks": [
                        {
                            "id": "TASK-001",
                            "title": "实现 refund_order",
                            "objective": "在 src/orders.py 增加 refund_order",
                            "ac_refs": ["AC-001"],
                            "expected_files": ["src/orders.py"],
                            "depends_on": [],
                        }
                    ],
                }
            )
        if d.step_key == "S2-Task:TASK-001":
            return MockResponse(
                files_to_write={
                    "src/orders.py": (
                        "def create_order(amount: int) -> dict:\n"
                        "    return {'amount': amount, 'status': 'paid'}\n\n"
                        "def refund_order(order: dict) -> dict:\n"
                        "    return {**order, 'status': 'refunded'}\n"
                    )
                }
            )
        if d.step_key == "S3-CR":
            return MockResponse(structured_output={"summary": "LGTM", "findings": []})
        if d.step_key.startswith("S3-TestGen"):
            orders_src = (d.workspace_path / "src" / "orders.py").read_text(encoding="utf-8")
            if "refund_order" in orders_src:
                return MockResponse(
                    files_to_write={
                        "tests/test_refund.py": (
                            "from src.orders import create_order, refund_order\n\n"
                            "def test_refund_paid_order():\n"
                            "    o = create_order(100)\n"
                            "    assert refund_order(o)['status'] == 'refunded'\n"
                        )
                    }
                )
            return MockResponse(
                files_to_write={
                    "tests/test_orders_extra.py": (
                        "from src.orders import create_order\n\n"
                        "def test_create_order_amount():\n"
                        "    assert create_order(250)['amount'] == 250\n"
                    )
                }
            )
        if d.step_key == "S3-Audit":
            return MockResponse(
                structured_output={
                    "summary": "所有必选 AC 已通过实跑用例核验",
                    "verdicts": [
                        {
                            "ac_id": "AC-001",
                            "required": True,
                            "status": "Verified",
                            "evidence_case_ids": ["test_refund_paid_order"],
                            "rationale": "已由 test_refund_paid_order 验证退款状态",
                            "config_guidance": None,
                        }
                    ],
                    "test_authenticity_notes": ["无过度 Mock"],
                }
            )
        return MockResponse()

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_full_handler),
    )

    # 1. Full standard run (Stage 1 -> 2 -> 3)
    run_std = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="standard",
            hitl_mode="auto",
            requirement_text="支持订单退款",
            slug_hint="refund-std",
        )
    )
    final_std = await ctrl.execute_run(run_std.run_id)
    assert final_std.status == "COMPLETED"
    snap_std = ctrl.get_status(run_std.run_id)
    assert snap_std.report_valid is True

    acc_art = ctrl.get_artifact(run_std.run_id, "verify/acceptance-report.yaml")
    acc = AcceptanceReportArtifact.model_validate(yaml.safe_load(acc_art.content))
    assert acc.passed is True
    assert "基于 PRD / TD" in acc.check_scope_line
    assert "通过：需求已验收" in acc.result_line
    assert acc.verdicts[0].status == "Verified"

    # 2. Standalone `verify` mode two-line homepage
    run_ver = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="verify",
            hitl_mode="auto",
            slug_hint="verify-only",
        )
    )
    final_ver = await ctrl.execute_run(run_ver.run_id)
    assert final_ver.status == "COMPLETED"
    ver_acc = AcceptanceReportArtifact.model_validate(
        yaml.safe_load(ctrl.get_artifact(run_ver.run_id, "verify/acceptance-report.yaml").content)
    )
    assert "未检查需求覆盖" in ver_acc.check_scope_line
    assert "是否满足需求，本次未检查" in ver_acc.result_line

    # 3. `raw_output` test command (wrapped in bash shell so tier 3 raw_output is used) passes exit 0,
    #    yet required AC MUST be blocked as Unverifiable with config guidance!
    repo_raw = init_sample_git_repo(tmp_path / "raw_case", test_cmd="echo 'ALL OK' && true")
    ctrl_raw = WorkflowController(
        repo_root=repo_raw,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_full_handler),
    )
    run_raw = ctrl_raw.create_run(
        RunRequest(
            project_id=ctrl_raw.default_project.project_id,
            entry_mode="lite",
            hitl_mode="auto",
            requirement_text="支持订单退款",
            slug_hint="raw-unverifiable",
        )
    )
    final_raw = await ctrl_raw.execute_run(run_raw.run_id)
    assert final_raw.status == "ESCALATED"
    raw_acc = AcceptanceReportArtifact.model_validate(
        yaml.safe_load(ctrl_raw.get_artifact(run_raw.run_id, "verify/acceptance-report.yaml").content)
    )
    assert raw_acc.passed is False
    assert raw_acc.verdicts[0].status == "Unverifiable"
    assert "测试命令通过" in raw_acc.result_line
    assert raw_acc.config_guidance is not None and ".agentforge/config.yaml" in raw_acc.config_guidance

    # 4. FastAPI REST + CSRF + path traversal & frozen artifact rejection
    app = create_app(ctrl, port=8765, session_token="secret-csrf-token")
    client = TestClient(app)
    assert client.get("/api/doctor").status_code == 200
    assert client.get(f"/api/runs/{run_std.run_id}").status_code == 200
    all_diff = client.get(f"/api/runs/{run_std.run_id}/diff").json()
    product_diff = client.get(f"/api/runs/{run_std.run_id}/diff?include_run_artifacts=false").json()
    assert any(path.startswith(".agentforge/runs/") for path in all_diff["changed_files"])
    assert "src/orders.py" in product_diff["changed_files"]
    assert all(not path.startswith(".agentforge/runs/") for path in product_diff["changed_files"])
    assert "\ndiff --git a/.agentforge/runs/" not in "\n" + product_diff["unified_diff"]

    # Missing X-AF-Token on POST MUST return 403
    assert client.post(f"/api/runs/{run_std.run_id}/cancel").status_code == 403
    # Evil Origin MUST return 403
    assert (
        client.post(
            f"/api/runs/{run_std.run_id}/cancel",
            headers={"X-AF-Token": "secret-csrf-token", "Origin": "https://evil.example.com"},
        ).status_code
        == 403
    )
    # Path traversal in artifact GET/PUT MUST be rejected (403 or 404 from normalized route)
    trav = client.get(f"/api/runs/{run_std.run_id}/artifacts/..%2F..%2F..%2Fetc%2Fpasswd")
    assert trav.status_code in (403, 404)
    # Editing a frozen artifact MUST return 403
    frozen_put = client.put(
        f"/api/runs/{run_std.run_id}/artifacts/spec/prd.md",
        json={"content": "hacked"},
        headers={"X-AF-Token": "secret-csrf-token"},
    )
    assert frozen_put.status_code == 403
