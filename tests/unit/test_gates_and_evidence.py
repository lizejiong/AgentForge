"""Unit tests for deterministic gates, false-positive defenses, error signatures, and evidence sufficiency (TD §9.1)."""

from __future__ import annotations

import json
from pathlib import Path

from agentforge.config.schema import DEFAULT_TEST_FILE_PATTERNS
from agentforge.contracts.base import ArtifactHeader
from agentforge.contracts.impl import AcceptanceCriterion, TaskDAGArtifact, TaskItem
from agentforge.contracts.verify import (
    ACVerdict,
    AuditDraft,
    TestCaseEvidence,
    TestReportArtifact,
    TestSummary,
)
from agentforge.kernel.command_runner import parse_go_test_json, parse_jest_json, parse_junit_xml
from agentforge.kernel.error_signature import compute_error_signature, update_error_repeat
from agentforge.kernel.gates import (
    CONFIG_GUIDANCE_MSG,
    enforce_evidence_sufficiency,
    run_diff_secret_scan,
    run_placeholder_check,
    run_plan_gate,
    run_test_regression_guard,
    run_test_scope_guard,
)
from agentforge.kernel.redactor import REDACTED, redact_text


def _make_dag(tasks: list[TaskItem], acs: list[AcceptanceCriterion] | None = None) -> TaskDAGArtifact:
    return TaskDAGArtifact(
        header=ArtifactHeader(
            artifact_id="TASK-DAG-1",
            artifact_type="task_dag",
            run_id="run_test",
            stage="stage2",
            producer="engine:test",
        ),
        acceptance_criteria=acs or [],
        tasks=tasks,
    )


def test_test_regression_guard_ignores_prod_code_and_blocks_test_skips_and_deletions() -> None:
    # TD §9.1 ①: Business code `query.skip(10)` MUST NOT false-positive!
    prod_diff = """diff --git a/src/repo.ts b/src/repo.ts
+++ b/src/repo.ts
@@ -10,0 +11,2 @@
+const items = query.skip(10).limit(20);
+return items;
"""
    res_prod = run_test_regression_guard(prod_diff, DEFAULT_TEST_FILE_PATTERNS)
    assert res_prod.passed, f"Unexpected false positive on business code: {res_prod.errors}"

    # Test files adding it.skip, t.Skip, @pytest.mark.skip, or deleting test functions MUST be blocked!
    bad_test_diff = """diff --git a/src/service.test.ts b/src/service.test.ts
+++ b/src/service.test.ts
@@ -1,0 +2,1 @@
+it.skip('should refund', () => {});
diff --git a/pkg/refund_test.go b/pkg/refund_test.go
+++ b/pkg/refund_test.go
@@ -5,0 +6,1 @@
+    t.Skip("temporarily disabled")
diff --git a/tests/test_refund.py b/tests/test_refund.py
+++ b/tests/test_refund.py
@@ -1,3 +1,2 @@
+@pytest.mark.skip(reason="flaky")
-def test_refund_edge_case():
"""
    res_bad = run_test_regression_guard(bad_test_diff, DEFAULT_TEST_FILE_PATTERNS)
    assert not res_bad.passed
    joined = "\n".join(res_bad.errors)
    assert "js_skip_only" in joined
    assert "go_t_skip" in joined
    assert "pytest_skip_xfail" in joined
    assert "test_refund_edge_case" in joined


def test_test_scope_guard_allows_same_dir_test_and_blocks_prod_file() -> None:
    # TD §9.1 ②: Same directory allows service_test.go while blocking service.go
    ok = run_test_scope_guard(["pkg/order/service_test.go", "tests/test_order.py"], DEFAULT_TEST_FILE_PATTERNS, "2026-run")
    assert ok.passed

    bad = run_test_scope_guard(["pkg/order/service_test.go", "pkg/order/service.go"], DEFAULT_TEST_FILE_PATTERNS, "2026-run")
    assert not bad.passed
    assert any("pkg/order/service.go" in e for e in bad.errors)


def test_diff_secret_scan_only_scans_added_lines() -> None:
    # TD §9.1 ③: Untouched context or removed legacy fake secret does NOT trigger; newly added key DOES trigger!
    legacy_only_diff = """diff --git a/src/legacy.py b/src/legacy.py
+++ b/src/legacy.py
@@ -1,2 +1,2 @@
-OLD_KEY = "sk-proj-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
+CLEAN_VAL = "hello_world"
"""
    assert run_diff_secret_scan(legacy_only_diff).passed

    new_secret_diff = """diff --git a/src/new.py b/src/new.py
+++ b/src/new.py
@@ -1,0 +2,1 @@
+TOKEN = "ghp_1234567890abcdef1234567890abcdef1234"
"""
    bad = run_diff_secret_scan(new_secret_diff)
    assert not bad.passed
    assert any("github_token" in e or "GitHub" in e for e in bad.errors)


def test_error_signature_consecutive_repeat_circuit_breaker() -> None:
    # TD §9.1 ④: Consecutive 2 identical error signatures trip early circuit breaker
    sig1 = compute_error_signature("2026-12-04T10:00:01Z AssertionError: refund failed at 0x7fff1234 (12ms)", "test")
    sig2 = compute_error_signature("2026-12-04T10:00:09Z AssertionError: refund failed at 0x7fff9999 (45ms)", "test")
    assert sig1 == sig2
    cnt1, trip1 = update_error_repeat(None, 0, sig1, threshold=2)
    assert cnt1 == 1 and not trip1
    cnt2, trip2 = update_error_repeat(sig1, cnt1, sig2, threshold=2)
    assert cnt2 == 2 and trip2


def test_plan_gate_cycles_waves_overlap_and_ac_coverage() -> None:
    # Valid 2-wave DAG
    t1 = TaskItem(id="TASK-001", title="A", objective="A", ac_refs=["AC-001"], expected_files=["a.py"])
    t2 = TaskItem(id="TASK-002", title="B", objective="B", ac_refs=["AC-002"], expected_files=["b.py"])
    t3 = TaskItem(id="TASK-003", title="C", objective="C", ac_refs=["AC-001"], expected_files=["a.py"], depends_on=["TASK-001"])
    dag = _make_dag([t1, t2, t3])
    res = run_plan_gate(dag, required_acs=["AC-001", "AC-002"])
    assert res.passed
    assert t1.wave == 1 and t2.wave == 1 and t3.wave == 2

    # Same-wave file overlap must fail
    t_ov1 = TaskItem(id="TASK-001", title="A", objective="A", ac_refs=["AC-001"], expected_files=["shared.py"])
    t_ov2 = TaskItem(id="TASK-002", title="B", objective="B", ac_refs=["AC-001"], expected_files=["shared.py"])
    ov_res = run_plan_gate(_make_dag([t_ov1, t_ov2]), required_acs=["AC-001"])
    assert not ov_res.passed
    assert any("overlap" in e for e in ov_res.errors)

    # Cycle detection (e.g. introduced by manual edit during HITL approval)
    tc1 = TaskItem(id="TASK-001", title="A", objective="A", ac_refs=["AC-001"], depends_on=["TASK-002"])
    tc2 = TaskItem(id="TASK-002", title="B", objective="B", ac_refs=["AC-001"], depends_on=["TASK-001"])
    cyc_res = run_plan_gate(_make_dag([tc1, tc2]), required_acs=["AC-001"])
    assert not cyc_res.passed
    assert any("cycle" in e.lower() for e in cyc_res.errors)


def test_raw_output_evidence_insufficiency_forces_unverifiable_and_blocks_gate() -> None:
    # TD §9.1 ⑥: Test command exit_code == 0, parse_mode == 'raw_output', no structured cases[] ->
    # even if S3-Audit claims Verified, engine MUST deterministically override to Unverifiable,
    # block required AC, and return config guidance!
    raw_report = TestReportArtifact(
        header=ArtifactHeader(
            artifact_id="TEST-001",
            artifact_type="test_report",
            run_id="run_1",
            stage="stage3",
            producer="engine:command_runner",
        ),
        verified_commit_sha="deadbeef" * 5,
        command="make test",
        exit_code=0,
        duration_ms=250,
        parse_mode="raw_output",
        summary=TestSummary(),
        cases=[],
        redacted_excerpt="ALL TESTS PASSED",
    )
    audit = AuditDraft(
        summary="Looks green",
        verdicts=[
            ACVerdict(
                ac_id="AC-001",
                required=True,
                status="Verified",
                evidence_case_ids=["test_refund_ok"],
                rationale="Summary says passed",
            )
        ],
    )
    verdicts, blocking, guidance = enforce_evidence_sufficiency(
        audit_draft=audit,
        test_report=raw_report,
        required_acs=["AC-001"],
    )
    assert verdicts[0].status == "Unverifiable"
    assert len(blocking) == 1
    assert "AC-001" in blocking[0]
    assert guidance == CONFIG_GUIDANCE_MSG

    # Now with structured pytest_junit evidence matching passed case -> Verified & zero blocking!
    structured_report = raw_report.model_copy(
        update={
            "parse_mode": "pytest_junit",
            "summary": TestSummary(total=1, passed=1, failed=0, pass_rate=100.0),
            "cases": [TestCaseEvidence(id="tests/test_refund.py::test_refund_ok", name="test_refund_ok", status="passed")],
        }
    )
    verdicts2, blocking2, guidance2 = enforce_evidence_sufficiency(
        audit_draft=audit,
        test_report=structured_report,
        required_acs=["AC-001"],
    )
    assert verdicts2[0].status == "Verified"
    assert blocking2 == []
    assert guidance2 is None


def test_tiered_test_parsers_and_redactor(tmp_path: Path) -> None:
    # JUnit XML
    junit_file = tmp_path / "junit.xml"
    junit_file.write_text(
        '<testsuite tests="2" failures="1"><testcase classname="test_a" name="test_ok" time="0.02"/>'
        '<testcase classname="test_a" name="test_fail" time="0.05"><failure message="boom"/></testcase></testsuite>',
        encoding="utf-8",
    )
    j_cases = parse_junit_xml(junit_file)
    assert len(j_cases) == 2
    assert j_cases[0].status == "passed"
    assert j_cases[1].status == "failed"

    # Go test -json
    go_stream = "\n".join(
        [
            json.dumps({"Action": "run", "Package": "pkg/x", "Test": "TestRefund"}),
            json.dumps({"Action": "pass", "Package": "pkg/x", "Test": "TestRefund", "Elapsed": 0.03}),
        ]
    )
    go_cases = parse_go_test_json(go_stream)
    assert len(go_cases) == 1 and go_cases[0].id == "pkg/x::TestRefund" and go_cases[0].status == "passed"

    # Jest JSON
    jest_file = tmp_path / "jest.json"
    jest_file.write_text(
        json.dumps(
            {
                "testResults": [
                    {
                        "name": "refund.test.ts",
                        "assertionResults": [
                            {"fullName": "refunds order", "status": "passed", "duration": 12},
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    jest_cases = parse_jest_json(jest_file)
    assert len(jest_cases) == 1 and jest_cases[0].status == "passed"

    # Redactor + placeholder check
    assert REDACTED in redact_text("Authorization: Bearer super_secret_token_value_1234567890")
    ph_diff = "diff --git a/app.py b/app.py\n+++ b/app.py\n@@ -1,0 +1,1 @@\n+raise NotImplementedError()\n"
    assert not run_placeholder_check(ph_diff, "slug").passed


async def test_explicit_report_ignores_stale_file_and_accepts_fresh_file(tmp_path: Path) -> None:
    """Fixed explicit report output_path must NEVER reuse a stale report from a prior run."""
    import os
    import subprocess
    import sys

    from agentforge.config.schema import TestReportConfig
    from agentforge.kernel.command_runner import CommandRunner

    runner = CommandRunner(timeout_sec=30)
    report_rel = "reports/junit.xml"
    report_path = tmp_path / report_rel
    report_path.parent.mkdir(parents=True, exist_ok=True)
    stale_xml = '<testsuite tests="1" failures="0"><testcase classname="test_old" name="test_stale_pass" time="0.01"/></testsuite>'
    report_path.write_text(stale_xml, encoding="utf-8")

    # 1. Command exits 0 WITHOUT writing a new report -> stale file ignored, downgraded to raw_output & Unverifiable
    rep_stale = await runner.run_tests_with_evidence(
        run_id="run_stale",
        verified_commit_sha="a" * 40,
        test_cmd="echo 'ran without writing xml'",
        cwd=tmp_path,
        report_cfg=TestReportConfig(format="junit", output_path=report_rel),
    )
    assert rep_stale.exit_code == 0
    assert rep_stale.parse_mode == "raw_output"
    assert rep_stale.cases == []
    assert "未检测到本轮新生成的测试报告文件" in rep_stale.redacted_excerpt

    audit_claiming_stale = AuditDraft(
        summary="Claimed verified from old report",
        verdicts=[
            ACVerdict(
                ac_id="AC-001",
                required=True,
                status="Verified",
                evidence_case_ids=["test_stale_pass"],
                rationale="Should be blocked because stale report was ignored",
            )
        ],
    )
    verdicts, blocking, guidance = enforce_evidence_sufficiency(
        audit_draft=audit_claiming_stale,
        test_report=rep_stale,
        required_acs=["AC-001"],
    )
    assert verdicts[0].status == "Unverifiable"
    assert len(blocking) == 1
    assert guidance == CONFIG_GUIDANCE_MSG

    # 2. Command writes a fresh report in THIS run -> parsed as explicit_junit and passes AC audit
    import shlex

    fresh_xml = '<testsuite tests="1" failures="0"><testcase classname="test_new" name="test_fresh_pass" time="0.02"/></testsuite>'
    py_code = f"from pathlib import Path; Path({report_rel!r}).write_text({fresh_xml!r}, encoding='utf-8')"
    write_cmd = f"{shlex.quote(sys.executable)} -c {shlex.quote(py_code)}"
    rep_fresh = await runner.run_tests_with_evidence(
        run_id="run_fresh",
        verified_commit_sha="b" * 40,
        test_cmd=write_cmd,
        cwd=tmp_path,
        report_cfg=TestReportConfig(format="junit", output_path=report_rel),
    )
    assert rep_fresh.exit_code == 0
    assert rep_fresh.parse_mode == "explicit_junit"
    assert [c.name for c in rep_fresh.cases] == ["test_fresh_pass"]

    # 3. Git-tracked report file is NOT deleted pre-run, yet still rejected as stale when unchanged
    git_repo = tmp_path / "tracked_repo"
    git_repo.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Dev",
        "GIT_AUTHOR_EMAIL": "dev@local",
        "GIT_COMMITTER_NAME": "Dev",
        "GIT_COMMITTER_EMAIL": "dev@local",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=str(git_repo), env=git_env, check=True, capture_output=True)
    tracked_report = git_repo / report_rel
    tracked_report.parent.mkdir(parents=True, exist_ok=True)
    tracked_report.write_text(stale_xml, encoding="utf-8")
    subprocess.run(["git", "add", report_rel], cwd=str(git_repo), env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "commit tracked report"], cwd=str(git_repo), env=git_env, check=True, capture_output=True)

    rep_tracked_stale = await runner.run_tests_with_evidence(
        run_id="run_tracked_stale",
        verified_commit_sha="c" * 40,
        test_cmd="echo 'no rewrite'",
        cwd=git_repo,
        report_cfg=TestReportConfig(format="junit", output_path=report_rel),
    )
    assert tracked_report.is_file()  # Preserved because tracked by git
    assert rep_tracked_stale.exit_code == 0
    assert rep_tracked_stale.parse_mode == "raw_output"
    assert rep_tracked_stale.cases == []
    assert "未检测到本轮新生成的测试报告文件" in rep_tracked_stale.redacted_excerpt
