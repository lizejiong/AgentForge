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
from agentforge.e2e.snapshot import snapshots_match


def is_report_execution_complete(report: E2eReportSummaryV1) -> bool:
    """Verify a raw summary.json report represents a complete, non-aborted execution.

    Prevents partial/interrupted reports saved during abnormal termination from
    satisfying formal acceptance.
    """
    if report.execution_status == "interrupted":
        return False
    if report.planned_case_count is not None and report.counts.total != report.planned_case_count:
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
    if run.planned_case_count is not None and run.counts.total != run.planned_case_count:
        return False
    return True


def select_latest_run(
    runs: Sequence[E2eRunSummary],
    *,
    purpose: Literal["acceptance", "diagnostic"] | None = None,
) -> E2eRunSummary | None:
    """Select the latest run strictly by platform-generated monotonic `sequence`.

    Never uses `finished_at` or `started_at` so late-arriving historical reports
    cannot overwrite newer formal runs.
    """
    filtered = [r for r in runs if purpose is None or r.purpose == purpose]
    if not filtered:
        return None
    # Higher monotonic sequence wins; list position breaks identical-sequence ties deterministically.
    best_idx, best_run = max(enumerate(filtered), key=lambda item: (item[1].sequence, item[0]))
    _ = best_idx
    return best_run


def find_active_waiver(
    waivers: Sequence[E2eWaiverRecord],
    snapshot: E2eAcceptanceSnapshot,
) -> E2eWaiverRecord | None:
    """Return the latest non-revoked waiver bound to `snapshot`, or None."""
    active = [w for w in waivers if w.is_active and snapshots_match(w.snapshot, snapshot)]
    if not active:
        return None
    return active[-1]


def check_run_acceptance_qualification(
    run: E2eRunSummary,
    plan: E2eTestPlan,
    snapshot: E2eAcceptanceSnapshot,
) -> tuple[bool, list[str], list[str]]:
    """Validate whether a formal acceptance run satisfies every gate condition.

    Returns `(passed, missing_or_incomplete_case_ids, failure_reasons)`.
    """
    reasons: list[str] = []
    required_ids = plan.required_case_ids

    if not required_ids:
        return False, [], ["empty_required_case_ids"]

    if run.purpose != "acceptance":
        reasons.append("diagnostic_run_cannot_satisfy_acceptance")

    if not snapshots_match(run.snapshot, snapshot):
        reasons.append("snapshot_mismatch")

    if not run.environment_confirmed:
        reasons.append("environment_not_confirmed")

    if not is_run_execution_complete(run):
        reasons.append("incomplete_execution")

    if run.status != "passed":
        reasons.append(f"run_status_{run.status}")

    if run.counts.total <= 0:
        reasons.append("zero_cases_executed")

    if run.counts.failed > 0 or run.counts.error > 0:
        reasons.append("formal_scope_has_failures")

    matched_set = set(run.matched_required_case_ids)
    skipped_set = set(run.skipped_required_case_ids)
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
) -> E2eAcceptanceSummary:
    """Pure-function E2E acceptance gate evaluator.

    - Zero side effects (no DB, file I/O, network, or system clock access).
    - Repo-count agnostic (no single-repo vs multi-repo branching).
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

    matching_acceptance_runs = [
        r for r in runs if r.purpose == "acceptance" and snapshots_match(r.snapshot, snapshot)
    ]
    current_acceptance_run = select_latest_run(matching_acceptance_runs)

    # Active waiver scoped strictly to current_snapshot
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
            r.purpose == "acceptance" and not snapshots_match(r.snapshot, snapshot)
            for r in runs
        ) or any(
            w.is_active and not snapshots_match(w.snapshot, snapshot)
            for w in waivers
        )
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
        current_acceptance_run, plan, snapshot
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
