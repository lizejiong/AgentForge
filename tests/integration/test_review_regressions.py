"""Workflow regressions for worktree bootstrapping and Stage 3 verification."""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

import pytest

from agentforge.config.loader import load_config, save_config
from agentforge.config.schema import AgentForgeConfig, GuardrailsConfig, ProjectCommandsConfig
from agentforge.contracts.verify import AcceptanceReportArtifact, FindingsArtifact
from agentforge.contracts.verify import TestReportArtifact as ReportArtifact
from agentforge.kernel.git_manager import GitManager
from tests.integration.helpers import (
    create_run,
    git_command,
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
    triage_response,
)


def _write_pytest_shim(path: Path, before_test: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\n{before_test}exec {shlex.quote(sys.executable)} -m pytest "$@"\n', encoding="utf-8")
    path.chmod(0o755)


async def test_integration_worktree_bootstraps_venv_for_baseline_and_stage3(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path / "venv_repo")
    (repo / ".agentforge" / "config.yaml").unlink()
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\nversion = '0.1.0'\n", encoding="utf-8")
    git_command(repo, "add", "pyproject.toml")
    git_command(repo, "commit", "-m", "chore: add pyproject.toml")
    _write_pytest_shim(repo / ".venv" / "bin" / "pytest")

    detected = load_config(repo)
    assert detected.project.test == [".venv/bin/pytest"]
    assert ".venv" in detected.project.worktree_bootstrap.symlinks

    def _handler(d):
        if d.step_key == "S2-Plan":
            return plan_response(planned_task("TASK-001", "src/orders.py"))
        if d.step_key == "S2-Task:TASK-001":
            return MockResponse(
                files_to_write={"src/orders.py": sample_order_source() + "\ndef is_paid(o: dict) -> bool:\n    return o.get('status') == 'paid'\n"}
            )
        if d.step_key == "S3-CR":
            return clean_review()
        if d.step_key == "S3-Audit":
            return passing_audit("test_create_order")
        return MockResponse()

    ctrl = mock_workflow(repo, _handler)
    run = create_run(ctrl, "lite", "venv-bootstrap", requirement_text="Add is_paid helper")
    assert (await ctrl.execute_run(run.run_id)).status == "COMPLETED"

    git = GitManager(repo)
    integ_dir = git.integration_dir(run.run_slug)
    assert (integ_dir / ".venv").is_symlink() and git.is_clean(integ_dir)
    assert not git_command(integ_dir, "ls-files", ".venv").strip()

    test_rep = read_run_artifact(ctrl, run.run_id, "verify/test-report.yaml", ReportArtifact)
    assert (test_rep.command, test_rep.exit_code, test_rep.parse_mode) == (".venv/bin/pytest", 0, "pytest_junit")


async def test_standalone_verify_blocks_when_test_cmd_missing(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path / "no_test_cmd")
    config = load_config(repo)
    config.project.test = None
    save_config(repo, config)

    ctrl = mock_workflow(repo, lambda d: clean_review() if d.step_key == "S3-CR" else MockResponse())
    run = create_run(ctrl, "verify", "missing-test-cmd")
    final = await ctrl.execute_run(run.run_id)
    assert final.status == "ESCALATED" and final.pause_reason == "ESCALATED_CHECK_FAILED"

    test_rep = read_run_artifact(ctrl, run.run_id, "verify/test-report.yaml", ReportArtifact)
    assert test_rep.parse_mode == "not_configured" and test_rep.exit_code == -1 and test_rep.command != "true"
    assert "未执行自动化测试" in ctrl.get_artifact(run.run_id, "verify/test-report.md").content

    acc = read_run_artifact(ctrl, run.run_id, "verify/acceptance-report.yaml", AcceptanceReportArtifact)
    assert acc.passed is False and "未执行自动化测试" in acc.result_line and "测试已通过" not in acc.result_line
    assert acc.config_guidance is not None and "project.test" in acc.config_guidance
    assert any("未执行自动化测试" in reason for reason in acc.blocking_reasons)


async def test_final_approval_refreshes_stale_report_and_reuses_fresh_report(tmp_path: Path) -> None:
    counter_file = tmp_path / "test_runs.log"
    pytest_shim = tmp_path / "fakebin" / "pytest"
    _write_pytest_shim(pytest_shim, f"echo run >> {shlex.quote(str(counter_file))}\n")
    repo = init_sample_git_repo(tmp_path / "final_approve_repo", test_cmd=[str(pytest_shim)])
    audit_calls = 0

    def _handler(d):
        nonlocal audit_calls
        if d.step_key == "S2-Plan":
            return plan_response(planned_task("TASK-001", "src/orders.py"))
        if d.step_key == "S2-Task:TASK-001":
            return MockResponse(files_to_write={"src/orders.py": sample_order_source()})
        if d.step_key == "S3-CR":
            return clean_review()
        if d.step_key == "S3-Audit":
            audit_calls += 1
            return passing_audit("test_create_order")
        return MockResponse()

    def _test_runs() -> int:
        return len(counter_file.read_text(encoding="utf-8").splitlines())

    ctrl = mock_workflow(repo, _handler)
    git = GitManager(repo)
    run = create_run(
        ctrl, "lite", "final-approval", hitl_mode="standard", requirement_text="Keep orders working"
    )
    paused = await ctrl.execute_run(run.run_id)
    assert paused.status == "PAUSED_HITL" and paused.current_step == "S3-FinalApproval"
    old_report_sha = paused.pause_context.get("approved_report_sha")
    assert old_report_sha and audit_calls == 1
    initial_test_count = _test_runs()

    integration = git.integration_dir(run.run_slug)
    (integration / "src" / "orders.py").write_text(sample_order_source() + "# post-report edit\n", encoding="utf-8")
    git.commit_all(integration, subject="feat: post-report modification")

    assert (await ctrl.approve(run.run_id, background=False)).status == "PAUSED_HITL"
    refreshed = ctrl.store.get_run(run.run_id)
    assert refreshed is not None and refreshed.current_step == "S3-FinalApproval"
    refreshed_test_count = _test_runs()
    assert refreshed_test_count > initial_test_count and audit_calls == 2
    assert refreshed.pause_context.get("approved_report_sha") not in (None, old_report_sha)

    head_before = git.get_head_sha(integration)
    report_before = ctrl.get_artifact(run.run_id, "verify/acceptance-report.yaml").content
    final_approve = await ctrl.approve(run.run_id, background=False)
    assert final_approve.ok is True and final_approve.status == "COMPLETED"
    assert _test_runs() == refreshed_test_count and audit_calls == 2
    assert git.get_head_sha(integration) == head_before
    assert ctrl.get_artifact(run.run_id, "verify/acceptance-report.yaml").content == report_before


@pytest.mark.parametrize(
    ("review_passes", "expected_status"),
    [pytest.param(True, "COMPLETED", id="approved-fix"), pytest.param(False, "ESCALATED", id="rejected-fix")],
)
async def test_triage_reviews_fix_before_retesting(tmp_path: Path, review_passes: bool, expected_status: str) -> None:
    timeline_file = tmp_path / "timeline.log"
    pytest_shim = tmp_path / "triage_bin" / "pytest"
    _write_pytest_shim(pytest_shim, f"echo TEST_RUN >> {shlex.quote(str(timeline_file))}\n")

    repo = init_sample_git_repo(tmp_path)
    save_config(
        repo,
        AgentForgeConfig(
            project=ProjectCommandsConfig(test=[str(pytest_shim)]),
            guardrails=GuardrailsConfig(max_cr_fix_rounds=1, max_triage_rounds=2),
        ),
    )
    git = GitManager(repo)
    rereview_prompts: list[str] = []
    repair_steps = ["S3-Triage:1", "S3-Fix:triage1", "S3-ReReview:triage1"]

    def _handler(d):
        if d.step_key in repair_steps:
            with timeline_file.open("a", encoding="utf-8") as fh:
                fh.write(f"{d.step_key}\n")
        if d.step_key == "S3-CR":
            return clean_review()
        if d.step_key == "S3-Triage:1":
            return triage_response("IMPLEMENTATION_DEFECT", "create_order returns 'broken' instead of 'paid'")
        if d.step_key == "S3-Fix:triage1":
            return MockResponse(files_to_write={"src/orders.py": sample_order_source()})
        if d.step_key == "S3-ReReview:triage1":
            rereview_prompts.append(d.prompt)
            return MockResponse(
                structured_output={
                    "summary": "Reviewed triage fix",
                    "results": [{"finding_id": "FND-TRIAGE-1", "closed": review_passes}],
                    "new_findings": [],
                }
            )
        return MockResponse()

    ctrl = mock_workflow(repo, _handler)
    run = create_run(ctrl, "verify", "triage-rereview")
    integ_dir = git.integration_dir(run.run_slug)
    (integ_dir / "src" / "orders.py").write_text(sample_order_source("broken"), encoding="utf-8")
    git.commit_all(integ_dir, subject="wip: introduce bug")

    assert (await ctrl.execute_run(run.run_id)).status == expected_status
    expected_events = ["TEST_RUN", *repair_steps] + (["TEST_RUN"] if review_passes else [])
    assert timeline_file.read_text(encoding="utf-8").splitlines() == expected_events
    assert len(rereview_prompts) == 1 and "'status': 'paid'" in rereview_prompts[0]

    acc = read_run_artifact(ctrl, run.run_id, "verify/acceptance-report.yaml", AcceptanceReportArtifact)
    assert acc.passed is review_passes
    assert any(
        fx.kind == "fix-squash" and "FND-TRIAGE-1" in fx.finding_ids and fx.rereview_passed is review_passes
        for fx in acc.fix_trail
    )
    if review_passes:
        findings = read_run_artifact(ctrl, run.run_id, "verify/findings.yaml", FindingsArtifact)
        assert next(f.status for f in findings.findings if f.id == "FND-TRIAGE-1") == "verified"


@pytest.mark.parametrize("mode, xml, reason", [
    ("verify", None, "缺少本轮"),
    ("verify", "<testcase name='bad'><failure/></testcase>", "用例失败"),
    ("verify", "<testcase name='ignored'><skipped/></testcase>", "全部测试"),
    ("verify", "<testcase name='ignored' status='notrun' result='suppressed'/>", "全部测试"),
    ("lite", "<testcase name='ok'/><testcase name='bad'><error/></testcase>", "用例失败"),
])
async def test_successful_wrapper_does_not_override_evidence(tmp_path, mode, xml, reason):
    repo = init_sample_git_repo(tmp_path)
    config = load_config(repo)
    # The project writes generated reports to a gitignored directory, including during Stage 2.
    (repo / ".gitignore").write_text("reports/\n" + (repo / ".gitignore").read_text())
    git_command(repo, "commit", "-am", "Ignore generated test results")
    # Simulate a wrapper swallowing a failed test runner's exit code.
    script = "print('OK')"
    if xml:
        payload = f"<testsuite>{xml}</testsuite>"
        script = ("from pathlib import Path; Path('reports').mkdir(exist_ok=True); "
                  f"Path('reports/result.xml').write_text({payload!r})")
    config.project.test = [sys.executable, "-c", script]
    config.project.test_report.format = "junit"
    config.project.test_report.output_path = "reports/result.xml"
    save_config(repo, config)
    steps = []

    def respond(d):
        steps.append(d.step_key)
        if d.step_key == "S2-LiteClarify":
            return MockResponse(text_output="```markdown\n# Context\nSimple repo\n```\n```yaml\nquestions: []\n```")
        if d.step_key == "S2-Plan":
            return plan_response(planned_task("TASK-001", "src/orders.py"))
        if d.step_key == "S2-Task:TASK-001":
            return MockResponse(files_to_write={"src/orders.py": sample_order_source() + "\ndef ping(): return True\n"})
        if d.step_key == "S3-CR":
            return clean_review()
        if d.step_key == "S3-Audit":
            return passing_audit("ok")
        return MockResponse()

    ctrl = mock_workflow(repo, respond)
    run = create_run(ctrl, mode, "evidence-check", requirement_text="Check orders")
    final = await ctrl.execute_run(run.run_id)
    assert final.status == "ESCALATED", final
    assert ctrl.store.get_step(run.run_id, 1, "S3-AutoTests").status == "FAILED"
    report = read_run_artifact(ctrl, run.run_id, "verify/test-report.yaml", ReportArtifact)
    assert report.exit_code == 0
    acc = read_run_artifact(ctrl, run.run_id, "verify/acceptance-report.yaml", AcceptanceReportArtifact)
    assert not acc.passed and reason in acc.result_line and "测试已通过" not in acc.result_line
    assert "S3-Audit" not in steps and not any(s.startswith("S3-Triage") for s in steps)
    # Reproduce a legacy run that had been marked completed with this evidence.
    ctrl.store.update_run(run.run_id, status="COMPLETED")
    snapshot = ctrl.get_status(run.run_id)
    assert snapshot.report_valid is False and reason in snapshot.report_validity_detail
