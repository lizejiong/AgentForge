"""Parameterized unit tests for Batch 2A acceptance."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from agentforge.e2e.acceptance import evaluate_e2e_acceptance, select_latest_run
from agentforge.e2e.models import (
    E2eAcceptanceSnapshot,
    E2eCounts,
    E2ePlannedCase,
    E2eRunSummary,
    E2eTestPlan,
    E2eWaiverRecord,
)
from agentforge.e2e.snapshot import build_acceptance_snapshot

T0 = datetime(2026, 12, 16, 6, 0, 0, tzinfo=timezone.utc)


def _plan(*, enabled: bool = True, repo_id: str = "web-app") -> E2eTestPlan:
    if not enabled:
        return E2eTestPlan(enabled=False)
    return E2eTestPlan(
        enabled=True,
        target_repo_id=repo_id,
        cases=[
            E2ePlannedCase(
                case_id="REQ-1-UI",
                ac_ids=["AC-1"],
                action="create",
                target_path="e2e/specs/req1-ui.spec.yaml",
                summary="Required UI flow",
                required=True,
                kind="web_ui",
            ),
            E2ePlannedCase(
                case_id="REQ-1-API",
                ac_ids=["AC-2"],
                action="reuse",
                target_path="e2e/specs/req1-api.spec.yaml",
                summary="Required API flow",
                required=True,
                kind="api_flow",
            ),
        ],
    )


def _snap(
    plan: E2eTestPlan, *, revision: int = 1, versions: dict[str, str] | None = None
) -> E2eAcceptanceSnapshot:
    return build_acceptance_snapshot(
        versions or {"web-app": "sha-v1"},
        plan,
        revision=revision,
    )


def _run(
    *,
    run_id: str = "run-1",
    sequence: int = 1,
    purpose: str = "acceptance",
    status: str = "passed",
    snapshot: E2eAcceptanceSnapshot | None = None,
    environment_confirmed: bool = True,
    execution_complete: bool | None = None,
    planned_case_count: int | None = 2,
    total: int = 2,
    passed: int = 2,
    failed: int = 0,
    skipped: int = 0,
    error: int = 0,
    matched_required: list[str] | None = None,
    missing_required: list[str] | None = None,
    skipped_required: list[str] | None = None,
    required_all_passed: bool = True,
    finished_offset_min: int = 1,
) -> E2eRunSummary:
    return E2eRunSummary(
        e2e_run_id=run_id,
        sequence=sequence,
        requirement_id="REQ-1",
        repo_id="web-app",
        purpose=purpose,  # type: ignore[arg-type]
        origin="local_run",
        scope="req",
        base_url="http://localhost:3000",
        status=status,  # type: ignore[arg-type]
        counts=E2eCounts(total=total, passed=passed, failed=failed, skipped=skipped, error=error),
        snapshot=snapshot,
        environment_confirmed=environment_confirmed,
        execution_complete=(
            execution_complete
            if execution_complete is not None
            else status in {"passed", "failed", "error"}
        ),
        planned_case_count=planned_case_count,
        matched_required_case_ids=["REQ-1-UI", "REQ-1-API"]
        if matched_required is None
        else matched_required,
        missing_required_case_ids=[] if missing_required is None else missing_required,
        skipped_required_case_ids=[] if skipped_required is None else skipped_required,
        required_all_passed=required_all_passed,
        started_at=T0,
        finished_at=None
        if status in {"queued", "running"}
        else T0 + timedelta(minutes=finished_offset_min),
    )


@pytest.mark.parametrize(
    ("scenario", "build_inputs", "expected_status"),
    [
        (
            "disabled_plan",
            lambda p, s: (_plan(enabled=False), s, [], [], True),
            "not_applicable",
        ),
        (
            "none_plan",
            lambda p, s: (None, s, [], [], True),
            "not_applicable",
        ),
        (
            "waiting_repos_flag_false",
            lambda p, s: (p, s, [], [], False),
            "waiting_repos",
        ),
        (
            "waiting_repos_snapshot_none",
            lambda p, s: (p, None, [], [], True),
            "waiting_repos",
        ),
        (
            "pending_no_runs",
            lambda p, s: (p, s, [], [], True),
            "pending",
        ),
        (
            "running_acceptance",
            lambda p, s: (
                p,
                s,
                [
                    _run(
                        status="running",
                        snapshot=s,
                        total=0,
                        passed=0,
                        matched_required=[],
                        required_all_passed=False,
                    )
                ],
                [],
                True,
            ),
            "running",
        ),
        (
            "passed_full_coverage",
            lambda p, s: (p, s, [_run(status="passed", snapshot=s)], [], True),
            "passed",
        ),
        (
            "passed_multi_repo_snapshot_same_logic",
            lambda p, s: (
                p,
                _snap(p, versions={"web-app": "sha1", "api-svc": "sha2", "worker": "sha3"}),
                [
                    _run(
                        status="passed",
                        snapshot=_snap(
                            p, versions={"worker": "sha3", "web-app": "sha1", "api-svc": "sha2"}
                        ),
                    )
                ],
                [],
                True,
            ),
            "passed",
        ),
        (
            "failed_run_status",
            lambda p, s: (
                p,
                s,
                [_run(status="failed", snapshot=s, passed=1, failed=1, required_all_passed=False)],
                [],
                True,
            ),
            "failed",
        ),
        (
            "error_run_status",
            lambda p, s: (
                p,
                s,
                [_run(status="error", snapshot=s, passed=1, error=1, required_all_passed=False)],
                [],
                True,
            ),
            "error",
        ),
        (
            "canceled_run_status",
            lambda p, s: (
                p,
                s,
                [
                    _run(
                        status="canceled",
                        snapshot=s,
                        total=0,
                        passed=0,
                        matched_required=[],
                        required_all_passed=False,
                    )
                ],
                [],
                True,
            ),
            "canceled",
        ),
        (
            "timed_out_run_status",
            lambda p, s: (
                p,
                s,
                [
                    _run(
                        status="timed_out",
                        snapshot=s,
                        total=0,
                        passed=0,
                        matched_required=[],
                        required_all_passed=False,
                    )
                ],
                [],
                True,
            ),
            "timed_out",
        ),
        (
            "interrupted_run_status",
            lambda p, s: (
                p,
                s,
                [
                    _run(
                        status="interrupted",
                        snapshot=s,
                        total=1,
                        passed=1,
                        matched_required=["REQ-1-UI"],
                        required_all_passed=False,
                    )
                ],
                [],
                True,
            ),
            "interrupted",
        ),
        (
            "waived_active_matching_snapshot",
            lambda p, s: (
                p,
                s,
                [_run(status="failed", snapshot=s, passed=1, failed=1, required_all_passed=False)],
                [
                    E2eWaiverRecord(
                        requirement_id="REQ-1",
                        waiver_id="w-1",
                        reason="Known staging env issue",
                        waived_at=T0,
                        snapshot=s,
                    )
                ],
                True,
            ),
            "waived",
        ),
        (
            "stale_after_snapshot_revision_bump",
            lambda p, s: (
                p,
                _snap(p, revision=2),
                [_run(status="passed", snapshot=_snap(p, revision=1))],
                [],
                True,
            ),
            "stale",
        ),
        (
            "stale_waiver_invalidated_by_snapshot_change",
            lambda p, s: (
                p,
                _snap(p, revision=2),
                [],
                [
                    E2eWaiverRecord(
                        requirement_id="REQ-1",
                        waiver_id="w-1",
                        reason="Old waiver",
                        waived_at=T0,
                        snapshot=_snap(p, revision=1),
                    )
                ],
                True,
            ),
            "stale",
        ),
        (
            "waiver_revoked_falls_back_to_failed_run",
            lambda p, s: (
                p,
                s,
                [_run(status="failed", snapshot=s, passed=1, failed=1, required_all_passed=False)],
                [
                    E2eWaiverRecord(
                        requirement_id="REQ-1",
                        waiver_id="w-1",
                        reason="Temporary waiver",
                        waived_at=T0,
                        snapshot=s,
                        revoked_at=T0 + timedelta(minutes=5),
                    )
                ],
                True,
            ),
            "failed",
        ),
        (
            "waiver_revoked_falls_back_to_passed_run",
            lambda p, s: (
                p,
                s,
                [_run(status="passed", snapshot=s)],
                [
                    E2eWaiverRecord(
                        requirement_id="REQ-1",
                        waiver_id="w-1",
                        reason="Temporary waiver",
                        waived_at=T0,
                        snapshot=s,
                        revoked_at=T0 + timedelta(minutes=5),
                    )
                ],
                True,
            ),
            "passed",
        ),
        (
            "unconfirmed_environment_cannot_pass",
            lambda p, s: (
                p,
                s,
                [_run(status="passed", snapshot=s, environment_confirmed=False)],
                [],
                True,
            ),
            "failed",
        ),
        (
            "incomplete_execution_cannot_pass",
            lambda p, s: (
                p,
                s,
                [
                    _run(
                        status="passed",
                        snapshot=s,
                        execution_complete=False,
                        total=2,
                        passed=2,
                        planned_case_count=2,
                    )
                ],
                [],
                True,
            ),
            "failed",
        ),
        (
            "partial_count_less_than_planned_cannot_pass",
            lambda p, s: (
                p,
                s,
                [
                    _run(
                        status="passed",
                        snapshot=s,
                        execution_complete=False,
                        total=2,
                        passed=2,
                        planned_case_count=3,
                    )
                ],
                [],
                True,
            ),
            "failed",
        ),
        (
            "missing_required_case_cannot_pass",
            lambda p, s: (
                p,
                s,
                [
                    _run(
                        status="passed",
                        snapshot=s,
                        matched_required=["REQ-1-UI"],
                        missing_required=["REQ-1-API"],
                        required_all_passed=False,
                    )
                ],
                [],
                True,
            ),
            "failed",
        ),
        (
            "skipped_required_case_cannot_pass",
            lambda p, s: (
                p,
                s,
                [
                    _run(
                        status="passed",
                        snapshot=s,
                        passed=1,
                        skipped=1,
                        skipped_required=["REQ-1-API"],
                        required_all_passed=False,
                    )
                ],
                [],
                True,
            ),
            "failed",
        ),
        (
            "non_required_case_failed_in_formal_scope_fails_gate",
            lambda p, s: (
                p,
                s,
                [
                    _run(
                        status="failed",
                        snapshot=s,
                        total=3,
                        planned_case_count=3,
                        passed=2,
                        failed=1,
                        required_all_passed=True,
                    )
                ],
                [],
                True,
            ),
            "failed",
        ),
    ],
)
def test_evaluate_e2e_acceptance_truth_table(
    scenario: str,
    build_inputs: Any,
    expected_status: str,
) -> None:
    base_plan = _plan()
    base_snap = _snap(base_plan)
    plan, snap, runs, waivers, ready = build_inputs(base_plan, base_snap)
    res = evaluate_e2e_acceptance(
        plan, snap, runs, waivers, repos_ready=ready, requirement_id="REQ-1"
    )
    assert res.status == expected_status, f"scenario={scenario}, reasons={res.reasons}"


def test_diagnostic_runs_never_affect_formal_acceptance_state() -> None:
    plan = _plan()
    snap = _snap(plan)

    # 1. Pending stays pending even if diagnostic grep run failed or passed
    diag_fail = _run(
        run_id="diag-1",
        sequence=10,
        purpose="diagnostic",
        status="failed",
        snapshot=snap,
        total=1,
        planned_case_count=1,
        passed=0,
        failed=1,
        matched_required=["REQ-1-UI"],
        required_all_passed=False,
    )
    res_pending = evaluate_e2e_acceptance(plan, snap, [diag_fail], [], requirement_id="REQ-1")
    assert res_pending.status == "pending"
    assert res_pending.latest_run is not None and res_pending.latest_run.e2e_run_id == "diag-1"
    assert res_pending.latest_acceptance_run is None

    # 2. Passed stays passed even after a failing partial diagnostic grep run with higher sequence
    formal_pass = _run(
        run_id="acc-1", sequence=1, purpose="acceptance", status="passed", snapshot=snap
    )
    res_passed = evaluate_e2e_acceptance(
        plan, snap, [formal_pass, diag_fail], [], requirement_id="REQ-1"
    )
    assert res_passed.status == "passed"
    assert res_passed.latest_acceptance_run is not None
    assert res_passed.latest_acceptance_run.e2e_run_id == "acc-1"


def test_monotonic_sequence_prevents_late_old_report_overwrite_and_detects_retest_failure() -> None:
    plan = _plan()
    snap = _snap(plan)

    # Late-arriving sequence=1 (passed, finished_at later) vs sequence=2 (failed, finished_at earlier)
    old_pass_late_arrival = _run(
        run_id="acc-seq-1",
        sequence=1,
        status="passed",
        snapshot=snap,
        finished_offset_min=30,
    )
    new_fail_earlier_finish = _run(
        run_id="acc-seq-2",
        sequence=2,
        status="failed",
        snapshot=snap,
        passed=1,
        failed=1,
        required_all_passed=False,
        finished_offset_min=5,
    )

    # Regardless of list order, sequence=2 must win over sequence=1
    res1 = evaluate_e2e_acceptance(
        plan, snap, [old_pass_late_arrival, new_fail_earlier_finish], [], requirement_id="REQ-1"
    )
    res2 = evaluate_e2e_acceptance(
        plan, snap, [new_fail_earlier_finish, old_pass_late_arrival], [], requirement_id="REQ-1"
    )
    assert res1.status == "failed"
    assert res2.status == "failed"
    assert (
        select_latest_run(
            [old_pass_late_arrival, new_fail_earlier_finish], purpose="acceptance"
        ).e2e_run_id
        == "acc-seq-2"
    )  # type: ignore[union-attr]

    # Conversely, if sequence=1 failed (arriving late) and sequence=2 passed, passed wins!
    old_fail_late = _run(
        run_id="acc-seq-1",
        sequence=1,
        status="failed",
        snapshot=snap,
        passed=1,
        failed=1,
        required_all_passed=False,
        finished_offset_min=99,
    )
    new_pass = _run(
        run_id="acc-seq-2",
        sequence=2,
        status="passed",
        snapshot=snap,
        finished_offset_min=2,
    )
    res_pass = evaluate_e2e_acceptance(
        plan, snap, [new_pass, old_fail_late], [], requirement_id="REQ-1"
    )
    assert res_pass.status == "passed"


def test_p0_1_run_summary_coverage_and_required_all_passed_invariants() -> None:
    from pydantic import ValidationError

    plan = _plan()
    snap = _snap(plan)

    # matched_required_case_ids cannot exceed counts.total
    with pytest.raises(ValidationError, match="counts.total"):
        _run(snapshot=snap, total=1, passed=1, matched_required=["REQ-1-UI", "REQ-1-API"])

    # matched and missing must be disjoint
    with pytest.raises(ValidationError, match="disjoint"):
        _run(
            snapshot=snap,
            matched_required=["REQ-1-UI"],
            missing_required=["REQ-1-UI"],
            required_all_passed=False,
        )

    # required_all_passed=True cannot coexist with skipped required or insufficient passed count
    with pytest.raises(ValidationError, match="contradicts|counts.passed"):
        _run(
            snapshot=snap,
            total=2,
            passed=1,
            failed=1,
            matched_required=["REQ-1-UI", "REQ-1-API"],
            required_all_passed=True,
        )


def test_p0_3_execution_complete_defaults_to_false() -> None:
    plan = _plan()
    snap = _snap(plan)

    # Direct E2eRunSummary without explicit execution_complete defaults to False -> cannot pass!
    default_incomplete = E2eRunSummary(
        e2e_run_id="run-legacy-default",
        sequence=1,
        requirement_id="REQ-1",
        repo_id="web-app",
        status="passed",
        counts=E2eCounts(total=2, passed=2),
        snapshot=snap,
        environment_confirmed=True,
        matched_required_case_ids=["REQ-1-UI", "REQ-1-API"],
        required_all_passed=True,
        started_at=T0,
        finished_at=T0 + timedelta(minutes=1),
    )
    assert default_incomplete.execution_complete is False
    res = evaluate_e2e_acceptance(plan, snap, [default_incomplete], [], requirement_id="REQ-1")
    assert res.status == "failed"
    assert "incomplete_execution" in res.reasons


def test_p0_4_snapshot_plan_hash_and_repo_id_checked_before_waivers() -> None:
    plan = _plan(repo_id="web-app")
    forged_snap = E2eAcceptanceSnapshot(
        versions={"web-app": "sha-v1"},
        plan_hash="sha256:forged_or_stale_plan_hash",
        revision=1,
    )
    waiver = E2eWaiverRecord(
        requirement_id="REQ-1",
        waiver_id="w-forged",
        reason="Tried to waive forged snapshot",
        waived_at=T0,
        snapshot=forged_snap,
    )

    # Even with an active waiver matching forged_snap, plan_hash mismatch must fail BEFORE waiver check!
    res = evaluate_e2e_acceptance(plan, forged_snap, [], [waiver], requirement_id="REQ-1")
    assert res.status == "failed"
    assert "snapshot_plan_hash_mismatch" in res.reasons

    # Mismatched run.repo_id vs plan.target_repo_id cannot pass formal acceptance
    valid_snap = _snap(plan)
    wrong_repo_run = _run(snapshot=valid_snap)
    wrong_repo_run.repo_id = "other-repo"
    res_repo = evaluate_e2e_acceptance(
        plan, valid_snap, [wrong_repo_run], [], requirement_id="REQ-1"
    )
    assert res_repo.status == "failed"
    assert "repo_id_mismatch" in res_repo.reasons


def test_p1_1_2_3_5_sequence_waiver_status_and_requirement_ownership_invariants() -> None:
    from pydantic import ValidationError

    plan = _plan()
    snap = _snap(plan)

    # P1-1: sequence must be >= 1 and duplicate sequences must raise (not silently pick by list order)
    with pytest.raises(ValidationError):
        _run(sequence=0, snapshot=snap)

    r1 = _run(run_id="r-a", sequence=1, snapshot=snap)
    r2 = _run(run_id="r-b", sequence=1, snapshot=snap)
    with pytest.raises(ValueError, match="Duplicate run sequence"):
        evaluate_e2e_acceptance(plan, snap, [r1, r2], [], requirement_id="REQ-1")

    # P1-2: only one active waiver per snapshot is allowed
    w1 = E2eWaiverRecord(
        requirement_id="REQ-1", waiver_id="w-1", reason="First", waived_at=T0, snapshot=snap
    )
    w2 = E2eWaiverRecord(
        requirement_id="REQ-1", waiver_id="w-2", reason="Second", waived_at=T0, snapshot=snap
    )
    with pytest.raises(ValueError, match="Multiple active waivers"):
        evaluate_e2e_acceptance(plan, snap, [], [w1, w2], requirement_id="REQ-1")

    # P1-3: running cannot have finished_at or execution_complete=True; passed must have finished_at
    with pytest.raises(ValidationError, match="Non-terminal"):
        E2eRunSummary(
            e2e_run_id="r-bad-running",
            sequence=1,
            requirement_id="REQ-1",
            status="running",
            execution_complete=True,
            started_at=T0,
        )
    with pytest.raises(ValidationError, match="must have finished_at"):
        E2eRunSummary(
            e2e_run_id="r-bad-passed",
            sequence=1,
            requirement_id="REQ-1",
            status="passed",
            started_at=T0,
            finished_at=None,
        )

    # P1-5: foreign requirement_id run must be rejected
    foreign_run = _run(run_id="r-foreign", sequence=1, snapshot=snap)
    foreign_run.requirement_id = "REQ-999"
    with pytest.raises(ValueError, match="belongs to requirement"):
        evaluate_e2e_acceptance(plan, snap, [foreign_run], [], requirement_id="REQ-1")


@pytest.mark.parametrize("count", [None, 1, 3])
def test_claimed_complete_requires_exact_planned_count(count: int | None) -> None:
    with pytest.raises(ValueError, match="planned_case_count"):
        _run(planned_case_count=count)


def test_all_skipped_cannot_claim_required_success() -> None:
    with pytest.raises(ValueError, match="counts.passed"):
        _run(passed=0, skipped=2)


def test_skipped_required_must_have_matched() -> None:
    with pytest.raises(ValueError, match="subset"):
        _run(
            passed=1,
            skipped=1,
            matched_required=["REQ-1-UI"],
            skipped_required=["REQ-1-API"],
            required_all_passed=False,
        )


def test_unknown_matched_id_cannot_satisfy_plan() -> None:
    plan = _plan()
    snap = _snap(plan)
    run = _run(
        snapshot=snap,
        total=3,
        passed=3,
        planned_case_count=3,
        matched_required=[*plan.required_case_ids, "unrelated"],
    )
    result = evaluate_e2e_acceptance(plan, snap, [run], [], requirement_id="REQ-1")
    assert result.status == "failed"
    assert "inconsistent_required_case_ids" in result.reasons


def test_missing_sequence_is_invalid() -> None:
    data = _run().model_dump(exclude={"sequence"})
    with pytest.raises(ValueError, match="sequence"):
        E2eRunSummary.model_validate(data)


@pytest.mark.parametrize("reverse", [True, False])
def test_conflicting_outcomes_with_same_sequence_rejected_in_both_orders(reverse: bool) -> None:
    plan = _plan()
    snap = _snap(plan)
    runs = [
        _run(snapshot=snap),
        _run(
            snapshot=snap,
            run_id="other",
            status="failed",
            failed=1,
            passed=1,
            required_all_passed=False,
        ),
    ]
    with pytest.raises(ValueError, match="Duplicate run sequence"):
        evaluate_e2e_acceptance(
            plan, snap, runs[::-1] if reverse else runs, [], requirement_id="REQ-1"
        )


def test_foreign_waiver_cannot_authorize_identical_snapshot() -> None:
    plan = _plan()
    snap = _snap(plan)
    waiver = E2eWaiverRecord(
        requirement_id="REQ-2", waiver_id="W", reason="reviewed", waived_at=T0, snapshot=snap
    )
    with pytest.raises(ValueError, match="belongs to requirement"):
        evaluate_e2e_acceptance(plan, snap, [], [waiver], requirement_id="REQ-1")


def test_waiver_requires_target_repo_version() -> None:
    plan = _plan()
    snap = _snap(plan, versions={"other": "v1"})
    waiver = E2eWaiverRecord(
        requirement_id="REQ-1", waiver_id="W", reason="reviewed", waived_at=T0, snapshot=snap
    )
    result = evaluate_e2e_acceptance(plan, snap, [], [waiver], requirement_id="REQ-1")
    assert result.status == "failed"
    assert "missing_target_version" in result.reasons


def test_changed_plan_invalidates_old_waiver_even_if_ids_unchanged() -> None:
    plan = _plan()
    snap = _snap(plan)
    waiver = E2eWaiverRecord(
        requirement_id="REQ-1", waiver_id="W", reason="reviewed", waived_at=T0, snapshot=snap
    )
    changed = plan.model_copy(update={"regression_tags": ["@P0"]})
    result = evaluate_e2e_acceptance(changed, snap, [], [waiver], requirement_id="REQ-1")
    assert result.status == "failed"
    assert "snapshot_plan_hash_mismatch" in result.reasons


@pytest.mark.parametrize("status", ["queued", "running", "interrupted", "timed_out", "canceled"])
def test_incomplete_lifecycle_cannot_claim_completion(status: str) -> None:
    with pytest.raises(ValueError, match="execution_complete"):
        _run(status=status, execution_complete=True)


def test_success_cannot_include_failed_optional_case() -> None:
    with pytest.raises(ValueError, match="contradicts"):
        _run(total=3, planned_case_count=3, failed=1)
