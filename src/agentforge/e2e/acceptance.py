"""Pure-function E2E acceptance gate evaluation (TD-AF-003 V1.2 Batch 2A)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from agentforge.e2e.models import (
    E2eAcceptanceSnapshot,
    E2eAcceptanceSummary,
    E2eReportSummaryV1,
    E2eRunSummary,
    E2eTestPlan,
    E2eWaiverRecord,
)
from agentforge.e2e.snapshot import compute_plan_hash, compute_snapshot_digest, snapshots_match


def is_report_execution_complete(report: E2eReportSummaryV1) -> bool:
    """Verify a raw summary.json report represents a complete, non-aborted execution.

    Legacy v1 reports lacking `execution_status` or `planned_case_count` can still be
    parsed for diagnostic inspection, but MUST return False here unless explicit
    execution completion evidence is present.
    """
    if report.execution_status != "completed":
        return False
    if report.planned_case_count is None:
        return False
    if report.counts.total != report.planned_case_count:
        return False
    if report.counts.total != len(report.cases):
        return False
    for case in report.cases:
        if not case.attempts:
            return False
        if case.status != case.attempts[-1].status:
            return False
    return True


def is_run_execution_complete(run: E2eRunSummary) -> bool:
    """Verify an E2eRunSummary represents a complete, non-truncated execution."""
    if not run.execution_complete:
        return False
    if run.status in {"queued", "running", "canceled", "timed_out", "interrupted"}:
        return False
    if run.finished_at is None:
        return False
    if run.planned_case_count is None or run.counts.total != run.planned_case_count:
        return False
    return True


def _validate_unique_sequences(runs: Sequence[E2eRunSummary]) -> None:
    seen_sequences: set[int] = set()
    for run in runs:
        if run.sequence in seen_sequences:
            raise ValueError(f"Duplicate run sequence detected: {run.sequence}")
        seen_sequences.add(run.sequence)


def select_latest_run(
    runs: Sequence[E2eRunSummary],
    *,
    purpose: Literal["acceptance", "diagnostic"] | None = None,
) -> E2eRunSummary | None:
    """Select the latest run strictly by platform-generated monotonic `sequence`.

    Rejects duplicate sequence numbers instead of silently breaking ties by list order.
    Never uses `finished_at` or `started_at`.
    """
    _validate_unique_sequences(runs)
    filtered = [r for r in runs if purpose is None or r.purpose == purpose]
    if not filtered:
        return None
    return max(filtered, key=lambda r: r.sequence)


def find_active_waiver(
    waivers: Sequence[E2eWaiverRecord],
    snapshot: E2eAcceptanceSnapshot,
) -> E2eWaiverRecord | None:
    """Return the unique non-revoked waiver bound to `snapshot`, or None.

    Rejects duplicate `waiver_id`s or multiple active waivers for the same snapshot.
    """
    seen_ids: set[str] = set()
    active_snapshots: set[str] = set()
    for w in waivers:
        if w.waiver_id in seen_ids:
            raise ValueError(f"Duplicate waiver_id detected: {w.waiver_id!r}")
        seen_ids.add(w.waiver_id)
        if w.is_active:
            digest = compute_snapshot_digest(w.snapshot)
            if digest in active_snapshots:
                raise ValueError("Multiple active waivers found for the same snapshot")
            active_snapshots.add(digest)

    active = [w for w in waivers if w.is_active and snapshots_match(w.snapshot, snapshot)]
    return active[0] if active else None


def check_run_acceptance_qualification(
    run: E2eRunSummary,
    plan: E2eTestPlan,
    snapshot: E2eAcceptanceSnapshot,
    *,
    requirement_id: str,
) -> tuple[bool, list[str], list[str]]:
    """Validate whether a formal acceptance run satisfies every gate condition.

    Returns `(passed, missing_or_incomplete_case_ids, failure_reasons)`.
    """
    reasons: list[str] = []
    required_ids = plan.required_case_ids

    if not required_ids:
        return False, [], ["empty_required_case_ids"]

    if not requirement_id.strip() or run.requirement_id != requirement_id:
        reasons.append("requirement_id_mismatch")

    if plan.target_repo_id and run.repo_id != plan.target_repo_id:
        reasons.append("repo_id_mismatch")

    if plan.target_repo_id not in snapshot.versions or snapshot.plan_hash != compute_plan_hash(
        plan
    ):
        reasons.append("invalid_current_snapshot")

    if run.purpose != "acceptance":
        reasons.append("diagnostic_run_cannot_satisfy_acceptance")

    if not snapshots_match(run.snapshot, snapshot):
        reasons.append("snapshot_mismatch")

    if run.origin == "imported" and not run.import_digest:
        reasons.append("unverified_imported_report")

    if not run.environment_confirmed:
        reasons.append("environment_not_confirmed")

    if not is_run_execution_complete(run):
        reasons.append("incomplete_execution")

    if run.status != "passed":
        reasons.append(f"run_status_{run.status}")

    if run.counts.total <= 0:
        reasons.append("zero_cases_executed")

    if run.counts.passed < len(required_ids):
        reasons.append("passed_count_less_than_required")

    if run.counts.failed > 0 or run.counts.error > 0:
        reasons.append("formal_scope_has_failures")

    matched_set = set(run.matched_required_case_ids)
    skipped_set = set(run.skipped_required_case_ids)
    if matched_set | set(run.missing_required_case_ids) != set(required_ids):
        reasons.append("inconsistent_required_case_ids")
    if not skipped_set <= matched_set or len(matched_set) > run.counts.total:
        reasons.append("invalid_required_coverage")
    missing_ids = [
        cid
        for cid in required_ids
        if cid not in matched_set or cid in skipped_set or cid in run.missing_required_case_ids
    ]
    if missing_ids:
        reasons.append("incomplete_required_coverage")

    if skipped_set & set(required_ids):
        reasons.append("required_case_skipped")

    if not run.required_all_passed:
        reasons.append("required_cases_not_all_passed")

    return len(reasons) == 0, missing_ids, reasons


def evaluate_e2e_acceptance(
    plan: E2eTestPlan | None,
    snapshot: E2eAcceptanceSnapshot | None,
    runs: Sequence[E2eRunSummary],
    waivers: Sequence[E2eWaiverRecord],
    *,
    repos_ready: bool = True,
    requirement_id: str,
) -> E2eAcceptanceSummary:
    """Pure-function E2E acceptance gate evaluator.

    - Zero side effects (no DB, file I/O, network, or system clock access).
    - Repo-count agnostic (no single-repo vs multi-repo branching).
    - Validates snapshot consistency (`versions`, `plan_hash`) BEFORE checking waivers.
    - Diagnostic runs never alter formal acceptance state.
    - Latest formal run is selected by monotonic `sequence`, never timestamps.
    """
    if plan is None or not plan.enabled:
        return E2eAcceptanceSummary(
            enabled=False,
            ready=repos_ready,
            status="not_applicable",
            current_snapshot=snapshot,
        )

    # Identity must come from the owning requirement, never from an imported report.
    if not requirement_id.strip():
        raise ValueError("requirement_id cannot be blank")
    for record in (*runs, *waivers):
        if record.requirement_id != requirement_id:
            raise ValueError(
                f"Evidence belongs to requirement {record.requirement_id!r}, expected {requirement_id!r}"
            )
    required_ids = plan.required_case_ids
    latest_run = select_latest_run(runs)
    latest_acceptance_run = select_latest_run(runs, purpose="acceptance")

    if not repos_ready or snapshot is None:
        return E2eAcceptanceSummary(
            enabled=True,
            ready=False,
            status="waiting_repos",
            current_snapshot=snapshot,
            latest_run=latest_run,
            latest_acceptance_run=latest_acceptance_run,
            required_case_ids=required_ids,
            missing_case_ids=list(required_ids),
            reasons=["waiting_repos"],
        )

    if not required_ids:
        return E2eAcceptanceSummary(
            enabled=True,
            ready=True,
            status="failed",
            current_snapshot=snapshot,
            latest_run=latest_run,
            latest_acceptance_run=latest_acceptance_run,
            required_case_ids=[],
            missing_case_ids=[],
            reasons=["empty_required_case_ids"],
        )

    # P0-4: Validate current snapshot integrity (non-empty versions + plan_hash match) BEFORE waiver lookup
    if plan.target_repo_id not in snapshot.versions:
        return E2eAcceptanceSummary(
            enabled=True,
            ready=True,
            status="failed",
            current_snapshot=snapshot,
            latest_run=latest_run,
            latest_acceptance_run=latest_acceptance_run,
            required_case_ids=required_ids,
            missing_case_ids=list(required_ids),
            reasons=["missing_target_version"],
        )

    expected_plan_hash = compute_plan_hash(plan)
    if snapshot.plan_hash != expected_plan_hash:
        return E2eAcceptanceSummary(
            enabled=True,
            ready=True,
            status="failed",
            current_snapshot=snapshot,
            latest_run=latest_run,
            latest_acceptance_run=latest_acceptance_run,
            required_case_ids=required_ids,
            missing_case_ids=list(required_ids),
            reasons=["snapshot_plan_hash_mismatch"],
        )

    matching_acceptance_runs = [
        r for r in runs if r.purpose == "acceptance" and snapshots_match(r.snapshot, snapshot)
    ]
    current_acceptance_run = select_latest_run(matching_acceptance_runs)

    if current_acceptance_run is not None and current_acceptance_run.external_drift:
        return E2eAcceptanceSummary(
            enabled=True, ready=True, status="stale", current_snapshot=snapshot,
            latest_run=latest_run, latest_acceptance_run=current_acceptance_run,
            required_case_ids=required_ids, missing_case_ids=list(required_ids),
            reasons=["external_environment_drift"],
        )

    # Active waiver scoped strictly to validated current_snapshot
    active_waiver = find_active_waiver(waivers, snapshot)
    if active_waiver is not None:
        return E2eAcceptanceSummary(
            enabled=True,
            ready=True,
            status="waived",
            current_snapshot=snapshot,
            latest_run=latest_run,
            latest_acceptance_run=current_acceptance_run or latest_acceptance_run,
            waiver=active_waiver,
            required_case_ids=required_ids,
            missing_case_ids=[],
        )

    # No qualifying acceptance run under current snapshot yet
    if current_acceptance_run is None:
        has_prior_acceptance_or_waiver = any(
            r.purpose == "acceptance" and not snapshots_match(r.snapshot, snapshot) for r in runs
        ) or any(w.is_active and not snapshots_match(w.snapshot, snapshot) for w in waivers)
        return E2eAcceptanceSummary(
            enabled=True,
            ready=True,
            status="stale" if has_prior_acceptance_or_waiver else "pending",
            current_snapshot=snapshot,
            latest_run=latest_run,
            latest_acceptance_run=latest_acceptance_run,
            required_case_ids=required_ids,
            missing_case_ids=list(required_ids),
            reasons=["snapshot_changed"] if has_prior_acceptance_or_waiver else [],
        )

    if current_acceptance_run.status in {"queued", "running"}:
        return E2eAcceptanceSummary(
            enabled=True,
            ready=True,
            status="running",
            current_snapshot=snapshot,
            latest_run=latest_run,
            latest_acceptance_run=current_acceptance_run,
            required_case_ids=required_ids,
            missing_case_ids=[],
        )

    if current_acceptance_run.status in {"canceled", "timed_out", "interrupted"}:
        return E2eAcceptanceSummary(
            enabled=True,
            ready=True,
            status=current_acceptance_run.status,
            current_snapshot=snapshot,
            latest_run=latest_run,
            latest_acceptance_run=current_acceptance_run,
            required_case_ids=required_ids,
            missing_case_ids=list(required_ids),
            reasons=[f"run_status_{current_acceptance_run.status}"],
        )

    if current_acceptance_run.status == "error":
        return E2eAcceptanceSummary(
            enabled=True,
            ready=True,
            status="error",
            current_snapshot=snapshot,
            latest_run=latest_run,
            latest_acceptance_run=current_acceptance_run,
            required_case_ids=required_ids,
            missing_case_ids=list(current_acceptance_run.missing_required_case_ids),
            reasons=["run_status_error"],
        )

    qualified, missing_ids, reasons = check_run_acceptance_qualification(
        current_acceptance_run,
        plan,
        snapshot,
        requirement_id=requirement_id,
    )
    return E2eAcceptanceSummary(
        enabled=True,
        ready=True,
        status="passed" if qualified else "failed",
        current_snapshot=snapshot,
        latest_run=latest_run,
        latest_acceptance_run=current_acceptance_run,
        required_case_ids=required_ids,
        missing_case_ids=missing_ids,
        reasons=reasons,
    )
