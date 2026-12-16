"""Unit tests for Batch 2A Python E2E models, TS Golden/Schema compatibility, and deterministic snapshots."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentforge.e2e.acceptance import is_report_execution_complete
from agentforge.e2e.models import (
    E2eAcceptanceManifestV1,
    E2eCounts,
    E2ePlannedCase,
    E2eReportSummaryV1,
    E2eTestPlan,
    E2eWaiverRecord,
)
from agentforge.e2e.snapshot import (
    build_acceptance_snapshot,
    compute_plan_hash,
    compute_snapshot_digest,
    snapshots_match,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = REPO_ROOT / "packages" / "e2e-core" / "fixtures" / "golden"


def _sample_plan(*, reverse_cases: bool = False) -> E2eTestPlan:
    cases = [
        E2ePlannedCase(
            case_id="ORDER-REFUND-UI",
            ac_ids=["AC-001", "AC-002"],
            action="create",
            target_path="e2e/specs/req-042/order-refund.spec.yaml",
            summary="Verify order refund UI",
            required=True,
            kind="web_ui",
        ),
        E2ePlannedCase(
            case_id="ORDER-API-ONLY",
            ac_ids=["AC-003"],
            action="reuse",
            target_path="e2e/specs/regression/order-api.spec.yaml",
            summary="Verify API order creation",
            required=True,
            kind="api_flow",
        ),
    ]
    if reverse_cases:
        cases = list(reversed(cases))
    return E2eTestPlan(
        enabled=True,
        target_repo_id="web-app",
        cases=cases,
        regression_tags=[],
    )


def test_golden_fixtures_parse_cleanly_in_python_models() -> None:
    manifest_raw = json.loads(
        (GOLDEN_DIR / "acceptance-manifest.v1.json").read_text(encoding="utf-8")
    )
    manifest = E2eAcceptanceManifestV1.model_validate(manifest_raw)
    assert manifest.requirement_id == "REQ-042"
    assert manifest.snapshot.revision == 1

    for filename in ("summary-passed.v1.json", "summary-failed-retry.v1.json"):
        raw = json.loads((GOLDEN_DIR / filename).read_text(encoding="utf-8"))
        report = E2eReportSummaryV1.model_validate(raw)
        assert report.schema_version == "1.0"
        assert is_report_execution_complete(report) is True

    # Legacy v1 report without execution_status / planned_case_count remains compatible
    legacy_raw = json.loads((GOLDEN_DIR / "summary-passed.v1.json").read_text(encoding="utf-8"))
    legacy_raw.pop("execution_status", None)
    legacy_raw.pop("planned_case_count", None)
    legacy_report = E2eReportSummaryV1.model_validate(legacy_raw)
    assert legacy_report.execution_status is None
    assert is_report_execution_complete(legacy_report) is False


def test_execution_completeness_rejects_interrupted_and_partial_reports() -> None:
    base_raw = json.loads((GOLDEN_DIR / "summary-passed.v1.json").read_text(encoding="utf-8"))

    interrupted = dict(base_raw, execution_status="interrupted")
    assert is_report_execution_complete(E2eReportSummaryV1.model_validate(interrupted)) is False

    partial = dict(base_raw, planned_case_count=5)
    assert is_report_execution_complete(E2eReportSummaryV1.model_validate(partial)) is False

    # Case with no attempts is incomplete
    no_attempts = json.loads(json.dumps(base_raw))
    no_attempts["cases"][0]["attempts"] = []
    assert is_report_execution_complete(E2eReportSummaryV1.model_validate(no_attempts)) is False


def test_model_validation_constraints() -> None:
    # Enabled plan requires at least one required=True case
    with pytest.raises(ValidationError, match="required=True"):
        E2eTestPlan(
            enabled=True,
            target_repo_id="web-app",
            cases=[
                E2ePlannedCase(
                    case_id="OPT-1",
                    action="create",
                    target_path="e2e/specs/opt.spec.yaml",
                    summary="Optional",
                    required=False,
                )
            ],
        )

    # target_path must be relative under e2e/
    for bad_path in ("/etc/passwd", "../e2e/a.yaml", "tests/a.yaml", "e2e"):
        with pytest.raises(ValidationError):
            E2ePlannedCase(
                case_id="C-1",
                action="create",
                target_path=bad_path,
                summary="Bad path",
            )

    # Counts total must equal sum of statuses
    with pytest.raises(ValidationError, match="counts.total"):
        E2eCounts(total=3, passed=1, failed=1, skipped=0, error=0)

    # Naive datetime rejected
    snap = build_acceptance_snapshot({"web-app": "abc123"}, _sample_plan(), revision=1)
    with pytest.raises(ValidationError):
        E2eWaiverRecord(
            requirement_id="REQ-1",
            waiver_id="w-1",
            reason="Verified manually",
            waived_at=datetime(2026, 12, 16, 10, 0, 0),  # naive
            snapshot=snap,
        )

    # Blank waiver reason rejected
    with pytest.raises(ValidationError, match="blank"):
        E2eWaiverRecord(
            requirement_id="REQ-1",
            waiver_id="w-2",
            reason="   ",
            waived_at=datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc),
            snapshot=snap,
        )


def test_snapshot_canonical_serialization_and_deterministic_sha256() -> None:
    p1 = _sample_plan(reverse_cases=False)
    p2 = _sample_plan(reverse_cases=True)
    assert compute_plan_hash(p1) == compute_plan_hash(p2)
    assert compute_plan_hash(p1).startswith("sha256:")

    s1 = build_acceptance_snapshot({"web-app": "aaa111", "api-svc": "bbb222"}, p1, revision=1)
    s2 = build_acceptance_snapshot({"api-svc": "bbb222", "web-app": "aaa111"}, p2, revision=1)
    assert s1 == s2
    assert compute_snapshot_digest(s1) == compute_snapshot_digest(s2)
    assert snapshots_match(s1, s2) is True

    # Changing revision, version SHA, or plan invalidates snapshot match
    s_rev2 = build_acceptance_snapshot({"web-app": "aaa111", "api-svc": "bbb222"}, p1, revision=2)
    s_sha = build_acceptance_snapshot({"web-app": "ccc333", "api-svc": "bbb222"}, p1, revision=1)
    assert snapshots_match(s1, s_rev2) is False
    assert snapshots_match(s1, s_sha) is False
    assert snapshots_match(s1, None) is False


def test_p0_2_report_summary_recomputes_counts_from_cases() -> None:
    raw = json.loads((GOLDEN_DIR / "summary-passed.v1.json").read_text(encoding="utf-8"))
    raw["counts"] = {"total": 2, "passed": 1, "failed": 1, "skipped": 0, "error": 0}
    with pytest.raises(ValidationError, match="does not match recomputed"):
        E2eReportSummaryV1.model_validate(raw)


def test_p1_4_snapshot_rejects_empty_versions_and_duplicate_normalized_repo_id() -> None:
    from agentforge.e2e.models import E2eAcceptanceSnapshot
    from agentforge.e2e.snapshot import normalize_versions

    with pytest.raises(ValidationError, match="empty|at least 1"):
        E2eAcceptanceSnapshot(versions={}, plan_hash="sha256:abc", revision=1)

    with pytest.raises(ValidationError, match="duplicate repo_id"):
        E2eAcceptanceSnapshot(
            versions={"web-app": "sha1", " web-app ": "sha2"},
            plan_hash="sha256:abc",
            revision=1,
        )

    with pytest.raises(ValueError, match="duplicate repo_id"):
        normalize_versions({"web-app": "sha1", " web-app ": "sha2"})


def test_p1_6_case_result_enforces_attempt_sequence_and_last_status_consistency() -> None:
    raw = json.loads((GOLDEN_DIR / "summary-failed-retry.v1.json").read_text(encoding="utf-8"))

    # Gap in attempt numbers [1, 3]
    bad_seq = json.loads(json.dumps(raw))
    bad_seq["cases"][0]["attempts"][1]["attempt"] = 3
    with pytest.raises(ValidationError, match="sequentially"):
        E2eReportSummaryV1.model_validate(bad_seq)

    # Case status != last attempt status
    bad_status = json.loads(json.dumps(raw))
    bad_status["cases"][0]["attempts"][1]["status"] = "failed"
    with pytest.raises(ValidationError, match="last attempt status"):
        E2eReportSummaryV1.model_validate(bad_status)

    # Case trace_id != last attempt trace_id
    bad_trace = json.loads(json.dumps(raw))
    bad_trace["cases"][0]["attempts"][1]["trace_id"] = "af-wrong-trace"
    with pytest.raises(ValidationError, match="last attempt trace_id"):
        E2eReportSummaryV1.model_validate(bad_trace)


@pytest.mark.parametrize("field", ["execution_status", "planned_case_count"])
def test_legacy_report_missing_either_proof_is_diagnostic_only(field: str) -> None:
    raw = json.loads((GOLDEN_DIR / "summary-passed.v1.json").read_text(encoding="utf-8"))
    del raw[field]
    assert not is_report_execution_complete(E2eReportSummaryV1.model_validate(raw))


def test_duplicate_attempt_number_is_invalid() -> None:
    raw = json.loads((GOLDEN_DIR / "summary-failed-retry.v1.json").read_text(encoding="utf-8"))
    raw["cases"][0]["attempts"][1]["attempt"] = 1
    with pytest.raises(ValidationError, match="sequentially"):
        E2eReportSummaryV1.model_validate(raw)


def test_failed_case_cannot_be_hidden_in_passed_counts() -> None:
    raw = json.loads((GOLDEN_DIR / "summary-failed-retry.v1.json").read_text(encoding="utf-8"))
    raw["counts"] = dict(total=2, passed=2, failed=0, skipped=0, error=0)
    with pytest.raises(ValidationError, match="recomputed"):
        E2eReportSummaryV1.model_validate(raw)
