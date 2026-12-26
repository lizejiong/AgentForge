"""Unit tests for deterministic gates, error signatures, test parsers, and evidence sufficiency."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from agentforge.config.schema import DEFAULT_TEST_FILE_PATTERNS
from agentforge.config.schema import TestReportConfig as ReportConfig
from agentforge.contracts.base import ArtifactHeader
from agentforge.contracts.impl import TaskDAGArtifact, TaskItem
from agentforge.contracts.verify import ACVerdict, AuditDraft
from agentforge.contracts.verify import TestCaseEvidence as CaseEvidence
from agentforge.contracts.verify import TestReportArtifact as ReportArtifact
from agentforge.contracts.verify import TestSummary as ReportSummary
from agentforge.kernel.command_runner import (
    CommandRunner,
    parse_go_test_json,
    parse_jest_json,
    parse_junit_xml,
)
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
from tests.integration.helpers import git_command


def _header(artifact_type: str, stage: str = "stage2") -> ArtifactHeader:
    return ArtifactHeader(
        artifact_id="ART-1",
        artifact_type=artifact_type,
        run_id="run_test",
        stage=stage,
        producer="engine:test",
    )


def _make_dag(*tasks: TaskItem) -> TaskDAGArtifact:
    return TaskDAGArtifact(header=_header("task_dag"), acceptance_criteria=[], tasks=list(tasks))


def test_test_regression_guard_ignores_prod_code_and_blocks_test_skips_and_deletions() -> None:
    prod_diff = (
        "diff --git a/src/repo.ts b/src/repo.ts\n"
        "+++ b/src/repo.ts\n"
        "@@ -10,0 +11,2 @@\n"
        "+const items = query.skip(10).limit(20);\n"
    )
    assert run_test_regression_guard(prod_diff, DEFAULT_TEST_FILE_PATTERNS).passed

    bad_diff = (
        "diff --git a/src/service.test.ts b/src/service.test.ts\n+++ b/src/service.test.ts\n"
        "@@ -1,0 +2,1 @@\n+it.skip('should refund', () => {});\n"
        "diff --git a/pkg/refund_test.go b/pkg/refund_test.go\n+++ b/pkg/refund_test.go\n"
        "@@ -5,0 +6,1 @@\n+    t.Skip(\"temporarily disabled\")\n"
        "diff --git a/tests/test_refund.py b/tests/test_refund.py\n+++ b/tests/test_refund.py\n"
        "@@ -1,3 +1,2 @@\n+@pytest.mark.skip(reason=\"flaky\")\n-def test_refund_edge_case():\n"
    )
    res = run_test_regression_guard(bad_diff, DEFAULT_TEST_FILE_PATTERNS)
    assert not res.passed
    joined = "\n".join(res.errors)
    for marker in ("js_skip_only", "go_t_skip", "pytest_skip_xfail", "test_refund_edge_case"):
        assert marker in joined

    deleted_file_diff = (
        "diff --git a/tests/test_deleted_suite.py b/tests/test_deleted_suite.py\n"
        "deleted file mode 100644\n"
        "--- a/tests/test_deleted_suite.py\n"
        "+++ /dev/null\n"
        "@@ -1,3 +0,0 @@\n"
        "-def test_must_not_disappear():\n"
        "-    assert True\n"
    )
    del_res = run_test_regression_guard(deleted_file_diff, DEFAULT_TEST_FILE_PATTERNS)
    assert not del_res.passed
    assert any("test_deleted_suite.py" in e and "test_must_not_disappear" in e for e in del_res.errors)


def test_test_scope_guard_allows_same_dir_test_and_blocks_prod_file() -> None:
    assert run_test_scope_guard(["pkg/order/service_test.go", "tests/test_order.py"], DEFAULT_TEST_FILE_PATTERNS, "run").passed
    bad = run_test_scope_guard(["pkg/order/service_test.go", "pkg/order/service.go"], DEFAULT_TEST_FILE_PATTERNS, "run")
    assert not bad.passed and any("pkg/order/service.go" in e for e in bad.errors)


def test_diff_secret_scan_only_scans_added_lines() -> None:
    legacy_removed = (
        "diff --git a/src/legacy.py b/src/legacy.py\n+++ b/src/legacy.py\n"
        "@@ -1,2 +1,2 @@\n-OLD_KEY = \"sk-proj-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"\n+CLEAN = \"ok\"\n"
    )
    assert run_diff_secret_scan(legacy_removed).passed

    new_secret = (
        "diff --git a/src/new.py b/src/new.py\n+++ b/src/new.py\n"
        "@@ -1,0 +2,1 @@\n+TOKEN = \"ghp_1234567890abcdef1234567890abcdef1234\"\n"
    )
    bad = run_diff_secret_scan(new_secret)
    assert not bad.passed and any("github_token" in e or "GitHub" in e for e in bad.errors)


def test_error_signature_consecutive_repeat_circuit_breaker() -> None:
    sig1 = compute_error_signature("2026-12-04T10:00:01Z AssertionError: refund failed at 0x7fff1234 (12ms)", "test")
    sig2 = compute_error_signature("2026-12-04T10:00:09Z AssertionError: refund failed at 0x7fff9999 (45ms)", "test")
    assert sig1 == sig2
    cnt1, trip1 = update_error_repeat(None, 0, sig1, threshold=2)
    cnt2, trip2 = update_error_repeat(sig1, cnt1, sig2, threshold=2)
    assert (cnt1, trip1, cnt2, trip2) == (1, False, 2, True)


def test_plan_gate_cycles_waves_overlap_and_ac_coverage() -> None:
    t1 = TaskItem(id="TASK-001", title="A", objective="A", ac_refs=["AC-001"], expected_files=["a.py"])
    t2 = TaskItem(id="TASK-002", title="B", objective="B", ac_refs=["AC-002"], expected_files=["b.py"])
    t3 = TaskItem(id="TASK-003", title="C", objective="C", ac_refs=["AC-001"], expected_files=["a.py"], depends_on=["TASK-001"])
    assert run_plan_gate(_make_dag(t1, t2, t3), required_acs=["AC-001", "AC-002"]).passed
    assert (t1.wave, t2.wave, t3.wave) == (1, 1, 2)

    ov = run_plan_gate(
        _make_dag(
            TaskItem(id="TASK-001", title="A", objective="A", ac_refs=["AC-001"], expected_files=["shared.py"]),
            TaskItem(id="TASK-002", title="B", objective="B", ac_refs=["AC-001"], expected_files=["shared.py"]),
        ),
        required_acs=["AC-001"],
    )
    assert not ov.passed and any("overlap" in e for e in ov.errors)

    cyc = run_plan_gate(
        _make_dag(
            TaskItem(id="TASK-001", title="A", objective="A", ac_refs=["AC-001"], depends_on=["TASK-002"]),
            TaskItem(id="TASK-002", title="B", objective="B", ac_refs=["AC-001"], depends_on=["TASK-001"]),
        ),
        required_acs=["AC-001"],
    )
    assert not cyc.passed and any("cycle" in e.lower() for e in cyc.errors)


def test_raw_output_evidence_insufficiency_forces_unverifiable_and_blocks_gate() -> None:
    raw_report = ReportArtifact(
        header=_header("test_report", stage="stage3"),
        verified_commit_sha="deadbeef" * 5,
        command="make test",
        exit_code=0,
        duration_ms=250,
        parse_mode="raw_output",
        summary=ReportSummary(),
        cases=[],
        redacted_excerpt="ALL TESTS PASSED",
    )
    audit = AuditDraft(
        summary="Looks green",
        verdicts=[ACVerdict(ac_id="AC-001", required=True, status="Verified", evidence_case_ids=["test_refund_ok"])],
    )
    verdicts, blocking, guidance = enforce_evidence_sufficiency(audit, raw_report, required_acs=["AC-001"])
    assert verdicts[0].status == "Unverifiable"
    assert len(blocking) == 1 and "AC-001" in blocking[0]
    assert guidance == CONFIG_GUIDANCE_MSG

    structured = raw_report.model_copy(
        update={
            "parse_mode": "pytest_junit",
            "summary": ReportSummary(total=1, passed=1, failed=0, pass_rate=100.0),
            "cases": [CaseEvidence(id="tests/test_refund.py::test_refund_ok", name="test_refund_ok", status="passed")],
        }
    )
    verdicts2, blocking2, guidance2 = enforce_evidence_sufficiency(audit, structured, required_acs=["AC-001"])
    assert verdicts2[0].status == "Verified" and blocking2 == [] and guidance2 is None


def test_tiered_test_parsers_and_redactor(tmp_path: Path) -> None:
    junit = tmp_path / "junit.xml"
    junit.write_text(
        '<testsuite tests="2" failures="1"><testcase classname="test_a" name="test_ok" time="0.02"/>'
        '<testcase classname="test_a" name="test_fail" time="0.05"><failure message="boom"/></testcase></testsuite>',
        encoding="utf-8",
    )
    assert [c.status for c in parse_junit_xml(junit)] == ["passed", "failed"]

    go_cases = parse_go_test_json(
        "\n".join([
            json.dumps({"Action": "run", "Package": "pkg/x", "Test": "TestRefund"}),
            json.dumps({"Action": "pass", "Package": "pkg/x", "Test": "TestRefund", "Elapsed": 0.03}),
        ])
    )
    assert len(go_cases) == 1 and (go_cases[0].id, go_cases[0].status) == ("pkg/x::TestRefund", "passed")

    jest = tmp_path / "jest.json"
    jest.write_text(
        json.dumps({"testResults": [{"name": "refund.test.ts", "assertionResults": [{"fullName": "refunds", "status": "passed", "duration": 12}]}]}),
        encoding="utf-8",
    )
    jest_cases = parse_jest_json(jest)
    assert len(jest_cases) == 1 and jest_cases[0].status == "passed"

    assert REDACTED in redact_text("Authorization: Bearer super_secret_token_value_1234567890")
    assert not run_placeholder_check("diff --git a/app.py b/app.py\n+++ b/app.py\n@@ -1,0 +1,1 @@\n+raise NotImplementedError()\n", "slug").passed


async def test_explicit_report_ignores_stale_file_and_accepts_fresh_file(tmp_path: Path) -> None:
    runner = CommandRunner(timeout_sec=30)
    report_rel = "reports/junit.xml"
    cfg = ReportConfig(format="junit", output_path=report_rel)
    stale_xml = '<testsuite tests="1" failures="0"><testcase classname="test_old" name="test_stale_pass" time="0.01"/></testsuite>'
    fresh_xml = '<testsuite tests="1" failures="0"><testcase classname="test_new" name="test_fresh_pass" time="0.02"/></testsuite>'

    report_path = tmp_path / report_rel
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(stale_xml, encoding="utf-8")

    # Stale untracked report is ignored when command does not regenerate it
    rep_stale = await runner.run_tests_with_evidence("run_stale", "a" * 40, [sys.executable, "-c", "print('ok')"], tmp_path, report_cfg=cfg)
    assert rep_stale.exit_code == 0 and rep_stale.parse_mode == "raw_output" and rep_stale.cases == []
    assert "未检测到本轮新生成的测试报告文件" in rep_stale.redacted_excerpt

    # Fresh report written during this run is parsed as explicit_junit
    py_code = f"from pathlib import Path; Path({report_rel!r}).write_text({fresh_xml!r}, encoding='utf-8')"
    rep_fresh = await runner.run_tests_with_evidence(
        "run_fresh", "b" * 40, [sys.executable, "-c", py_code], tmp_path, report_cfg=cfg
    )
    assert rep_fresh.exit_code == 0 and rep_fresh.parse_mode == "explicit_junit"
    assert [c.name for c in rep_fresh.cases] == ["test_fresh_pass"]

    # Git-tracked stale report is preserved on disk yet still rejected when unchanged
    git_repo = tmp_path / "tracked_repo"
    git_repo.mkdir()
    git_command(git_repo, "init", "-b", "main")
    tracked = git_repo / report_rel
    tracked.parent.mkdir(parents=True, exist_ok=True)
    tracked.write_text(stale_xml, encoding="utf-8")
    git_command(git_repo, "add", report_rel)
    git_command(git_repo, "commit", "-m", "commit tracked report")

    rep_tracked = await runner.run_tests_with_evidence("run_tracked", "c" * 40, [sys.executable, "-c", "print('ok')"], git_repo, report_cfg=cfg)
    assert tracked.is_file()
    assert rep_tracked.exit_code == 0 and rep_tracked.parse_mode == "raw_output" and rep_tracked.cases == []


def test_diff_prompt_truncation_notice_and_compact_audit_evidence() -> None:
    from agentforge.contracts.verify import FindingItem
    from agentforge.prompts.stage3 import build_audit_prompt, build_code_review_prompt
    from agentforge.stages.stage3 import (
        _format_compact_test_evidence_for_audit,
        _normalize_new_findings,
    )

    # 1. Overlong diff must warn explicitly and include the complete changed-file manifest
    big_body = "\n".join(f"+line_{i} = {'x' * 80}" for i in range(220))
    big_diff = (
        f"diff --git a/src/first.py b/src/first.py\n--- a/src/first.py\n+++ b/src/first.py\n@@ -1,0 +1,220 @@\n{big_body}\n"
        "diff --git a/src/second_hidden.py b/src/second_hidden.py\n--- a/src/second_hidden.py\n+++ b/src/second_hidden.py\n@@ -1,0 +1,2 @@\n+def second():\n+    return 2\n"
    )
    cr_prompt = build_code_review_prompt(big_diff, "spec", "requirement").render()
    assert "Diff 总长度" in cr_prompt and "Read" in cr_prompt
    assert "`src/first.py`" in cr_prompt
    assert "`src/second_hidden.py`" in cr_prompt and "未在下方 Diff 中展示" in cr_prompt

    # 2. Compact audit evidence preserves all case IDs even with 250+ test cases (>6000 chars)
    cases = [
        CaseEvidence(id=f"tests/test_suite_{i // 10}.py::test_case_{i:03d}", name=f"test_case_{i:03d}", status="passed")
        for i in range(250)
    ]
    report = ReportArtifact(
        header=_header("test_report", stage="stage3"),
        verified_commit_sha="a" * 40,
        command="pytest",
        exit_code=0,
        duration_ms=1000,
        parse_mode="pytest_junit",
        summary=ReportSummary(total=250, passed=250, failed=0, pass_rate=100.0),
        cases=cases,
    )
    compact = _format_compact_test_evidence_for_audit(report)
    audit_prompt = build_audit_prompt(["AC-001"], [], "spec", "findings: []", compact).render()
    assert "tests/test_suite_0.py::test_case_000 | passed" in audit_prompt
    assert "tests/test_suite_24.py::test_case_249 | passed" in audit_prompt

    # 3. AI-returned findings are forced back to open with waiver/fix metadata cleared
    raw_findings = [
        FindingItem(
            id="FND-001",
            severity="Critical",
            file="src/orders.py",
            title="Missing auth check",
            description="No permission check",
            status="waived",
            waiver_reason="model self-waived",
            fixed_in_commit="deadbeef",
            verified_in_round=1,
        )
    ]
    normalized = _normalize_new_findings(raw_findings)
    assert normalized[0].status == "open"
    assert normalized[0].waiver_reason is None
    assert normalized[0].fixed_in_commit is None
    assert normalized[0].verified_in_round is None



def test_suite_failures_are_not_lost_when_individual_cases_pass(tmp_path):
    report = tmp_path / "result.xml"
    report.write_text('<testsuite errors="1"><testcase name="ok"/></testsuite>')
    assert not parse_junit_xml(report)
    report.write_text(json.dumps({"success": False, "testResults": [
        {"assertionResults": [{"status": "passed", "title": "ok"}]},
        {"status": "failed", "name": "orders", "assertionResults": []},
    ]}))
    assert [case.status for case in parse_jest_json(report)] == ["passed", "error"]
    stream = '{"Package":"a","Test":"ok","Action":"pass"}\n{"Package":"b","Action":"fail"}'
    assert [case.status for case in parse_go_test_json(stream)] == ["passed", "error"]


def test_incomplete_native_reports_do_not_credit_a_passing_subset(tmp_path: Path) -> None:
    path = tmp_path / "result.xml"
    path.write_text('<testsuite tests="1" disabled="1"><testcase name="ignored" status="notrun" '
                    'result="suppressed"/></testsuite>')
    assert [case.status for case in parse_junit_xml(path)] == ["skipped"]
    for counts in ['tests="2"', 'skipped="1"', 'disabled="1"', 'errors="1"']:
        path.write_text(f'<testsuites><testsuite {counts}><testcase name="ok"/></testsuite></testsuites>')
        assert not parse_junit_xml(path)

    passed = '{"Action":"pass","Package":"a","Test":"TestA"}'
    running = '{"Action":"run","Package":"a","Test":"TestB"}'
    started = '{"Action":"start","Package":"a"}'
    assert not parse_go_test_json(f"{passed}\n{running}")
    assert not parse_go_test_json(passed + '\n{"Action":"fail"')
    assert not parse_go_test_json(f"{started}\n{passed}")
    assert len(parse_go_test_json(f'{started}\n{passed}\n{{"Action":"pass","Package":"a"}}')) == 1

    data = {"numTotalTests": 5, "numPassedTests": 0, "numPendingTests": 5,
            "testResults": [{"name": "orders", "assertionResults": [{"title": "ok", "status": "passed"}]}]}
    path.write_text(json.dumps(data))
    assert not parse_jest_json(path)
    data.update(numTotalTests=3, numPassedTests=1, numPendingTests=1, numTodoTests=1)
    data["testResults"][0]["assertionResults"].extend([
        {"title": "later", "status": "todo"}, {"title": "pending", "status": "pending"},
    ])
    path.write_text(json.dumps(data))
    assert [case.status for case in parse_jest_json(path)] == ["passed", "skipped", "skipped"]


async def test_report_metadata_changes_and_identical_regeneration(tmp_path: Path) -> None:
    git_command(tmp_path, "init", "-b", "main")
    xml = '<testsuite tests="1"><testcase name="ok"/></testsuite>'
    path = tmp_path / "tracked.xml"
    path.write_text(xml)
    (tmp_path / ".gitignore").write_text("generated/\n")
    git_command(tmp_path, "add", ".gitignore", path.name)
    git_command(tmp_path, "commit", "-m", "tracked report")

    async def run(output, script):
        return await CommandRunner().run_tests_with_evidence(
            "run_report", "b" * 40, [sys.executable, "-c", "from pathlib import Path; " + script],
            tmp_path, report_cfg=ReportConfig(format="junit", output_path=output),
        )

    for op in ("chmod(0o600)", "touch()"):
        report = await run(path.name, f"Path('tracked.xml').{op}")
        assert report.exit_code == 0 and not report.cases and path.read_text() == xml

    pattern = "generated/TEST-*.xml"
    script = (f"Path('generated/TEST-real.xml').write_text({xml!r}); "
              """Path('generated/TEST-empty.xml').write_text('<testsuite tests="0"/>')""")
    for _ in range(2):
        assert (await run(pattern, script)).summary.passed == 1
    assert not (await run(pattern, "pass")).cases
    assert (tmp_path / "generated/TEST-real.xml").read_text() == xml
    assert not (await run(pattern, script + "; Path('generated/TEST-bad.xml').write_text('broken')")).cases
