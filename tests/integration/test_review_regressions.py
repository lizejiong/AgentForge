"""Regression integration tests for the 4 review findings on f11ea10:
1. [P1] Integration worktree bootstraps dependencies (e.g. .venv/bin/pytest) for baseline, BASIC, and Stage 3 tests.
2. [P1] Missing test_cmd never falls back to 'true'; standalone verify blocks and reports '未执行自动化测试'.
3. [P1] Final approval validates the approved report/commit without re-running tests or audit; stale commits trigger re-verification and re-pause.
4. [P2] Production code fixes triggered by S3-Triage (IMPLEMENTATION_DEFECT) run diff-only S3-ReReview before re-running tests.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agentforge.config.loader import load_config, save_config
from agentforge.config.schema import AgentForgeConfig, GuardrailsConfig, ProjectCommandsConfig
from agentforge.contracts.verify import (
    AcceptanceReportArtifact,
    FindingsArtifact,
    TestReportArtifact,
)
from agentforge.control.controller import WorkflowController
from agentforge.control.models import RunRequest
from agentforge.kernel.git_manager import GitManager
from tests.integration.helpers import init_sample_git_repo
from tests.mocks.mock_adapter import MockAgentAdapter, MockResponse


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.mark.asyncio
async def test_integration_worktree_bootstraps_venv_for_baseline_and_stage3(tmp_path: Path) -> None:
    """[P1-1] Main repo with .venv/bin/pytest (and NO .gitignore for .venv) must pass
    S2-Baseline, S2-BasicCheck, and S3-AutoTests in the integration worktree without exit 127
    and without committing .venv into git history.
    """
    repo = init_sample_git_repo(tmp_path / "venv_repo")
    # Remove pre-written config so detector auto-detects .venv/bin/pytest + symlinks=[".venv"]
    (repo / ".agentforge" / "config.yaml").unlink()
    # Add pyproject.toml marker so Python detector triggers
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\nversion = '0.1.0'\n", encoding="utf-8")
    subprocess.run(["git", "add", "pyproject.toml"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: add pyproject.toml"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Tester",
            "GIT_AUTHOR_EMAIL": "tester@local",
            "GIT_COMMITTER_NAME": "Tester",
            "GIT_COMMITTER_EMAIL": "tester@local",
        },
    )

    # Create a real executable .venv/bin/pytest in main repo (deliberately NOT listed in .gitignore)
    _write_executable(
        repo / ".venv" / "bin" / "pytest",
        f"#!/usr/bin/env bash\nexec {sys.executable} -m pytest \"$@\"\n",
    )

    # Confirm auto-detection picks relative .venv/bin/pytest and symlink .venv
    detected = load_config(repo)
    assert detected.project.test == ".venv/bin/pytest"
    assert ".venv" in detected.project.worktree_bootstrap.symlinks

    def _handler(d):
        if d.step_key == "S2-Plan":
            return MockResponse(
                structured_output={
                    "summary": "Add greeting helper",
                    "acceptance_criteria": [
                        {"id": "AC-001", "description": "Order creation works", "required": True},
                    ],
                    "tasks": [
                        {
                            "id": "TASK-001",
                            "title": "Add helper function",
                            "objective": "Add helper to src/orders.py",
                            "depends_on": [],
                            "ac_refs": ["AC-001"],
                            "expected_files": ["src/orders.py"],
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
                        "def is_paid(order: dict) -> bool:\n"
                        "    return order.get('status') == 'paid'\n"
                    )
                }
            )
        if d.step_key == "S3-CR":
            return MockResponse(structured_output={"summary": "clean", "findings": []})
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse()
        if d.step_key == "S3-Audit":
            return MockResponse(
                structured_output={
                    "summary": "verified",
                    "verdicts": [
                        {
                            "ac_id": "AC-001",
                            "required": True,
                            "status": "Verified",
                            "evidence_case_ids": ["test_create_order"],
                            "rationale": "Verified by pytest",
                        }
                    ],
                }
            )
        return MockResponse()

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_handler),
    )
    run = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="lite",
            hitl_mode="auto",
            requirement_text="Add is_paid helper",
            slug_hint="venv-bootstrap",
            skip_plan_approval=True,
        )
    )
    final = await ctrl.execute_run(run.run_id)
    assert final.status == "COMPLETED"

    git = GitManager(repo)
    integ_dir = git.integration_dir(run.run_slug)
    assert (integ_dir / ".venv").is_symlink()
    assert git.is_clean(integ_dir) is True

    # Ensure .venv was NEVER committed into integration branch history
    tracked_venv = subprocess.run(
        ["git", "ls-files", ".venv"],
        cwd=str(integ_dir),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert tracked_venv == ""

    # Verify Stage 3 ran .venv/bin/pytest and collected JUnit evidence
    test_rep = TestReportArtifact.model_validate(
        yaml.safe_load(ctrl.get_artifact(run.run_id, "verify/test-report.yaml").content)
    )
    assert test_rep.command == ".venv/bin/pytest"
    assert test_rep.exit_code == 0
    assert test_rep.parse_mode == "pytest_junit"


@pytest.mark.asyncio
async def test_standalone_verify_blocks_when_test_cmd_missing(tmp_path: Path) -> None:
    """[P1-2] When project.test is missing/empty, Stage 3 must NOT fall back to 'true'.
    Standalone verify must block passing, report '未执行自动化测试', and prompt configuring project.test.
    """
    repo = init_sample_git_repo(tmp_path / "no_test_cmd")
    # Explicitly clear project.test in config
    save_config(
        repo,
        AgentForgeConfig(
            project=ProjectCommandsConfig(test=None, build=None, lint=None, e2e=None),
        ),
    )

    def _handler(d):
        if d.step_key == "S3-CR":
            return MockResponse(structured_output={"summary": "代码审查无阻塞项", "findings": []})
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse()
        return MockResponse()

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_handler),
    )
    run = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="verify",
            hitl_mode="auto",
            slug_hint="missing-test-cmd",
        )
    )
    final = await ctrl.execute_run(run.run_id)
    assert final.status == "ESCALATED"
    assert final.pause_reason == "ESCALATED_CHECK_FAILED"

    test_rep = TestReportArtifact.model_validate(
        yaml.safe_load(ctrl.get_artifact(run.run_id, "verify/test-report.yaml").content)
    )
    assert test_rep.parse_mode == "not_configured"
    assert test_rep.exit_code == -1
    assert test_rep.command != "true"

    test_md = ctrl.get_artifact(run.run_id, "verify/test-report.md").content
    assert "未执行自动化测试" in test_md

    acc = AcceptanceReportArtifact.model_validate(
        yaml.safe_load(ctrl.get_artifact(run.run_id, "verify/acceptance-report.yaml").content)
    )
    assert acc.passed is False
    assert "未执行自动化测试" in acc.result_line
    assert "测试已通过" not in acc.result_line
    assert acc.config_guidance is not None and "project.test" in acc.config_guidance
    assert any("未执行自动化测试" in reason for reason in acc.blocking_reasons)


@pytest.mark.asyncio
async def test_final_approval_reuses_valid_report_and_retriggers_on_stale_commit(tmp_path: Path) -> None:
    """[P1-3]
    1. Clicking final approval when report & commit are still valid completes immediately
       WITHOUT re-running tests, WITHOUT re-invoking S3-Audit, and WITHOUT creating a second report-archive commit.
    2. If a new commit lands on the integration branch before final approval, the stale approval
       is cleared, Stage 3 re-verifies, and pauses again at S3-FinalApproval with the NEW report.
    """
    counter_file = tmp_path / "test_runs.log"
    wrapper_script = tmp_path / "counting_pytest.sh"
    _write_executable(
        wrapper_script,
        (
            "#!/usr/bin/env bash\n"
            f"echo run >> {counter_file}\n"
            f"exec {sys.executable} -m pytest \"$@\"\n"
        ),
    )

    repo = init_sample_git_repo(tmp_path / "final_approve_repo", test_cmd=str(wrapper_script))
    # Configure explicit junit? No, pytest wrapper doesn't start with 'pytest', so use direct pytest
    # via a symlink named `pytest` inside a temp bin dir so Tier 2 JUnit detection still works!
    bin_dir = tmp_path / "fakebin"
    pytest_shim = bin_dir / "pytest"
    _write_executable(
        pytest_shim,
        (
            "#!/usr/bin/env bash\n"
            f"echo run >> {counter_file}\n"
            f"exec {sys.executable} -m pytest \"$@\"\n"
        ),
    )
    save_config(
        repo,
        AgentForgeConfig(
            project=ProjectCommandsConfig(test=str(pytest_shim)),
        ),
    )

    audit_calls = 0

    def _handler(d):
        nonlocal audit_calls
        if d.step_key == "S2-Plan":
            return MockResponse(
                structured_output={
                    "summary": "Plan",
                    "acceptance_criteria": [{"id": "AC-001", "description": "Order works", "required": True}],
                    "tasks": [
                        {
                            "id": "TASK-001",
                            "title": "Touch orders",
                            "objective": "Keep orders working",
                            "depends_on": [],
                            "ac_refs": ["AC-001"],
                            "expected_files": ["src/orders.py"],
                        }
                    ],
                }
            )
        if d.step_key == "S2-Task:TASK-001":
            return MockResponse(
                files_to_write={
                    "src/orders.py": "def create_order(amount: int) -> dict:\n    return {'amount': amount, 'status': 'paid'}\n"
                }
            )
        if d.step_key == "S3-CR":
            return MockResponse(structured_output={"summary": "ok", "findings": []})
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse()
        if d.step_key == "S3-Audit":
            audit_calls += 1
            return MockResponse(
                structured_output={
                    "summary": f"audit call #{audit_calls}",
                    "verdicts": [
                        {
                            "ac_id": "AC-001",
                            "required": True,
                            "status": "Verified",
                            "evidence_case_ids": ["test_create_order"],
                            "rationale": f"Verified on audit #{audit_calls}",
                        }
                    ],
                }
            )
        return MockResponse()

    def _test_run_count() -> int:
        if not counter_file.is_file():
            return 0
        return len([ln for ln in counter_file.read_text(encoding="utf-8").splitlines() if ln.strip()])

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_handler),
    )
    git = GitManager(repo)

    # --- Case A: Valid report -> final approve must NOT re-run tests or S3-Audit ---
    run_a = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="lite",
            hitl_mode="standard",
            requirement_text="Final approval reuse test",
            slug_hint="final-ok",
            skip_plan_approval=True,
        )
    )
    paused_a = await ctrl.execute_run(run_a.run_id)
    assert paused_a.status == "PAUSED_HITL"
    assert paused_a.current_step == "S3-FinalApproval"

    integ_a = git.integration_dir(run_a.run_slug)
    head_before_a = git.get_head_sha(integ_a)
    acc_before_a = ctrl.get_artifact(run_a.run_id, "verify/acceptance-report.yaml").content
    test_count_before_a = _test_run_count()
    audit_before_a = audit_calls
    assert audit_before_a == 1

    approve_a = await ctrl.approve(run_a.run_id, background=False)
    assert approve_a.ok is True
    assert approve_a.status == "COMPLETED"
    assert _test_run_count() == test_count_before_a  # ZERO extra test runs
    assert audit_calls == audit_before_a  # ZERO extra audit agent invocations
    assert git.get_head_sha(integ_a) == head_before_a  # ZERO extra archive commits
    assert ctrl.get_artifact(run_a.run_id, "verify/acceptance-report.yaml").content == acc_before_a

    # --- Case B: New commit lands after report -> final approve detects stale, re-verifies, and pauses again ---
    run_b = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="lite",
            hitl_mode="standard",
            requirement_text="Final approval stale test",
            slug_hint="final-stale",
            skip_plan_approval=True,
        )
    )
    paused_b = await ctrl.execute_run(run_b.run_id)
    assert paused_b.status == "PAUSED_HITL"
    assert paused_b.current_step == "S3-FinalApproval"
    report_sha_v1 = paused_b.pause_context.get("approved_report_sha")
    assert report_sha_v1

    integ_b = git.integration_dir(run_b.run_slug)
    # Land a new code commit on integration branch after the report was archived
    (integ_b / "src" / "orders.py").write_text(
        "def create_order(amount: int) -> dict:\n    # post-report edit\n    return {'amount': amount, 'status': 'paid'}\n",
        encoding="utf-8",
    )
    git.commit_all(integ_b, subject="feat: post-report modification")

    test_count_before_b = _test_run_count()
    audit_before_b = audit_calls

    stale_approve = await ctrl.approve(run_b.run_id, background=False)
    assert stale_approve.status == "PAUSED_HITL"
    run_b_re = ctrl.store.get_run(run_b.run_id)
    assert run_b_re is not None and run_b_re.current_step == "S3-FinalApproval"
    assert _test_run_count() > test_count_before_b
    assert audit_calls == audit_before_b + 1
    report_sha_v2 = run_b_re.pause_context.get("approved_report_sha")
    assert report_sha_v2 and report_sha_v2 != report_sha_v1

    # Now approving the newly generated report completes cleanly with zero extra runs
    test_count_v2 = _test_run_count()
    audit_v2 = audit_calls
    final_approve = await ctrl.approve(run_b.run_id, background=False)
    assert final_approve.ok is True
    assert final_approve.status == "COMPLETED"
    assert _test_run_count() == test_count_v2
    assert audit_calls == audit_v2


@pytest.mark.asyncio
async def test_triage_implementation_defect_fix_runs_rereview_before_retest(tmp_path: Path) -> None:
    """[P2-4]
    1. When S3-Triage classifies a test failure as IMPLEMENTATION_DEFECT, the fix applied by
       S3-Fix:triage1 must undergo independent diff-only S3-ReReview:triage1 BEFORE tests re-run,
       recording rereview_passed=True in fix_trail and marking FND-TRIAGE-1 as verified.
    2. When S3-ReReview:triage1 rejects the fix (closed=False), Stage 3 does NOT pass and records
       rereview_passed=False.
    """
    timeline: list[str] = []
    timeline_file = tmp_path / "timeline.log"
    bin_dir = tmp_path / "triage_bin"
    pytest_shim = bin_dir / "pytest"
    _write_executable(
        pytest_shim,
        (
            "#!/usr/bin/env bash\n"
            f"echo TEST_RUN >> {timeline_file}\n"
            f"exec {sys.executable} -m pytest \"$@\"\n"
        ),
    )

    repo = init_sample_git_repo(tmp_path / "triage_rereview_pass")
    save_config(
        repo,
        AgentForgeConfig(
            project=ProjectCommandsConfig(test=str(pytest_shim)),
            guardrails=GuardrailsConfig(max_cr_fix_rounds=1, max_triage_rounds=2),
        ),
    )
    git = GitManager(repo)
    rereview_prompts: list[str] = []

    def _record(ev: str) -> None:
        timeline.append(ev)
        with timeline_file.open("a", encoding="utf-8") as fh:
            fh.write(f"{ev}\n")

    def _pass_handler(d):
        if d.step_key == "S3-CR":
            return MockResponse(structured_output={"summary": "initial cr ok", "findings": []})
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse()
        if d.step_key == "S3-Triage:1":
            _record("S3-Triage:1")
            return MockResponse(
                structured_output={
                    "root_cause": "IMPLEMENTATION_DEFECT",
                    "summary": "create_order returns wrong status 'broken' instead of 'paid'",
                    "affected_files": ["src/orders.py"],
                    "failing_tests": ["test_create_order"],
                    "recommended_action": "Return status='paid'",
                }
            )
        if d.step_key == "S3-Fix:triage1":
            _record("S3-Fix:triage1")
            return MockResponse(
                files_to_write={
                    "src/orders.py": "def create_order(amount: int) -> dict:\n    return {'amount': amount, 'status': 'paid'}\n"
                }
            )
        if d.step_key == "S3-ReReview:triage1":
            _record("S3-ReReview:triage1")
            rereview_prompts.append(d.prompt)
            return MockResponse(
                structured_output={
                    "summary": "Triage fix verified cleanly",
                    "results": [{"finding_id": "FND-TRIAGE-1", "closed": True, "comment": "Status fixed to paid"}],
                    "new_findings": [],
                }
            )
        return MockResponse()

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_pass_handler),
    )
    run = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="verify",
            hitl_mode="auto",
            slug_hint="triage-rereview-ok",
        )
    )
    integ_dir = git.integration_dir(run.run_slug)
    (integ_dir / "src" / "orders.py").write_text(
        "def create_order(amount: int) -> dict:\n    return {'amount': amount, 'status': 'broken'}\n",
        encoding="utf-8",
    )
    git.commit_all(integ_dir, subject="wip: introduce bug caught by tests")

    final = await ctrl.execute_run(run.run_id)
    assert final.status == "COMPLETED"

    # Verify strict execution order: TEST_RUN (fail) -> S3-Triage:1 -> S3-Fix:triage1 -> S3-ReReview:triage1 -> TEST_RUN (pass)
    events = [ln.strip() for ln in timeline_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert events == ["TEST_RUN", "S3-Triage:1", "S3-Fix:triage1", "S3-ReReview:triage1", "TEST_RUN"]
    assert len(rereview_prompts) == 1
    assert "'status': 'paid'" in rereview_prompts[0]

    acc = AcceptanceReportArtifact.model_validate(
        yaml.safe_load(ctrl.get_artifact(run.run_id, "verify/acceptance-report.yaml").content)
    )
    assert acc.passed is True
    assert any(
        fx.kind == "fix-squash" and "FND-TRIAGE-1" in fx.finding_ids and fx.rereview_passed is True
        for fx in acc.fix_trail
    )

    findings = FindingsArtifact.model_validate(
        yaml.safe_load(ctrl.get_artifact(run.run_id, "verify/findings.yaml").content)
    )
    triage_fnd = next(f for f in findings.findings if f.id == "FND-TRIAGE-1")
    assert triage_fnd.status == "verified"

    # --- Part B: Re-review rejects the triage fix -> must block passing and NOT re-run tests ---
    timeline_file.unlink()

    def _reject_handler(d):
        if d.step_key == "S3-ReReview:triage1":
            _record("S3-ReReview:triage1")
            return MockResponse(
                structured_output={
                    "summary": "Fix introduced unsafe logic",
                    "results": [{"finding_id": "FND-TRIAGE-1", "closed": False, "comment": "Incomplete fix"}],
                    "new_findings": [],
                }
            )
        return _pass_handler(d)

    ctrl2 = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_reject_handler),
    )
    run2 = ctrl2.create_run(
        RunRequest(
            project_id=ctrl2.default_project.project_id,
            entry_mode="verify",
            hitl_mode="auto",
            slug_hint="triage-rereview-fail",
        )
    )
    integ_dir2 = git.integration_dir(run2.run_slug)
    (integ_dir2 / "src" / "orders.py").write_text(
        "def create_order(amount: int) -> dict:\n    return {'amount': amount, 'status': 'broken'}\n",
        encoding="utf-8",
    )
    git.commit_all(integ_dir2, subject="wip: bug with failed rereview")

    final2 = await ctrl2.execute_run(run2.run_id)
    assert final2.status == "ESCALATED"
    events2 = [ln.strip() for ln in timeline_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    # Tests must NOT be re-run after re-review failed
    assert events2 == ["TEST_RUN", "S3-Triage:1", "S3-Fix:triage1", "S3-ReReview:triage1"]

    acc2 = AcceptanceReportArtifact.model_validate(
        yaml.safe_load(ctrl2.get_artifact(run2.run_id, "verify/acceptance-report.yaml").content)
    )
    assert acc2.passed is False
    assert any(
        fx.kind == "fix-squash" and "FND-TRIAGE-1" in fx.finding_ids and fx.rereview_passed is False
        for fx in acc2.fix_trail
    )
