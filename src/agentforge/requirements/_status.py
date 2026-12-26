"""Requirement progress snapshots, status projection, and summaries."""

from __future__ import annotations

import tempfile
from pathlib import Path

from agentforge.control.resolver import make_project_id
from agentforge.e2e.acceptance import evaluate_e2e_acceptance
from agentforge.requirements._managed_repos import RepositoryConflict
from agentforge.requirements.models import (
    CrossRepoIntegrationSummary,
    DeliveryPlan,
    IntegrationProgress,
    Repository,
    RepositoryProgress,
    RequirementRecord,
    RequirementStatus,
    RequirementSummary,
)
from agentforge.requirements.prd import (
    render_enterprise_prd,
)
from agentforge.requirements.workspace import (
    make_writable_and_remove,
)


class RequirementStatusMixin:
    def _snapshot(self, repo: Repository, commit: str) -> Path:
        self.validate_frozen_checkout(repo)
        # Commit-addressed snapshots are reused for the same registered repository.
        repo_key = make_project_id(repo.path)
        destination = self.store.root / "snapshots" / repo_key / commit
        if not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            tree = Path(tempfile.mkdtemp(dir=destination.parent))
            try:
                self._export_commit(repo.path, commit, tree, read_only=True)
                try:
                    tree.rename(destination)
                except OSError:
                    if not destination.is_dir():
                        raise
            finally:
                if tree.exists():
                    make_writable_and_remove(tree)
        return destination

    def _repository_progress(
        self, record: RequirementRecord, plan: DeliveryPlan
    ) -> list[RepositoryProgress]:
        repositories = self._frozen_repositories(record)
        candidates = {repo.repo_id: repo for repo in record.candidates}
        result = []
        for scope in plan.repositories:
            repo_id = scope.repo_id
            if scope.role == "reference":
                result.append(
                    RepositoryProgress(
                        repo_id=repo_id,
                        status="reference",
                        verified_commit_sha=candidates[repo_id].base_commit_sha,
                    )
                )
                continue
            try:
                ctrl = self._controller(repositories[repo_id])
            except (KeyError, OSError, RepositoryConflict) as exc:
                result.append(
                    RepositoryProgress(
                        repo_id=repo_id,
                        run_id=record.run_ids.get(repo_id),
                        status="UNAVAILABLE",
                        detail=str(exc),
                    )
                )
                continue
            run_id = record.run_ids[repo_id]
            run = ctrl.store.get_run(run_id)
            if run is None:
                result.append(RepositoryProgress(repo_id=repo_id, status="pending"))
                continue
            snap = ctrl.get_status(run_id)
            valid = snap.status == "COMPLETED" and snap.report_valid is True
            status = "STALE" if snap.status == "COMPLETED" and not valid else snap.status
            detail = (
                snap.pause_context.get("message")
                or snap.pause_context.get("error")
                or snap.report_validity_detail
                or ""
            )
            result.append(
                RepositoryProgress(
                    repo_id=repo_id,
                    run_id=run_id,
                    status=status,
                    branch=snap.integration_branch,
                    verified_commit_sha=snap.verified_commit_sha if valid else None,
                    current_stage=snap.current_stage,
                    current_step=snap.current_step,
                    pause_kind=str(snap.pause_context.get("kind") or "") or None,
                    detail=detail,
                )
            )
        return result

    def status(self, requirement_id: str) -> RequirementStatus:
        record = self.store.get(requirement_id)
        return self._status_for_record(record)

    def _status_for_record(self, record: RequirementRecord) -> RequirementStatus:
        prd_markdown = render_enterprise_prd(record, record.plan) if record.plan is not None else ""
        if not record.approved_at or record.plan is None:
            return RequirementStatus(
                requirement=record,
                status="draft",
                prd_markdown=prd_markdown,
                repositories=[],
                integration=[],
            )
        repos = self._repository_progress(record, record.plan)
        versions = {
            repo.repo_id: repo.verified_commit_sha for repo in repos if repo.verified_commit_sha
        }
        integration = []
        for ac in record.plan.acceptance:
            if ac.scope != "integration":
                continue
            matrix = {repo: versions[repo] for repo in ac.repo_ids if repo in versions}
            evidence = record.evidence.get(ac.id)
            state = "pending"
            if evidence:
                state = (
                    "stale"
                    if matrix != evidence.versions
                    else ("passed" if evidence.passed else "failed")
                )
            integration.append(
                IntegrationProgress(
                    ac_id=ac.id, status=state, expected_versions=matrix, evidence=evidence
                )
            )
        required = {ac.id for ac in record.plan.acceptance if ac.required}
        repo_states = {repo.status for repo in repos if repo.status != "reference"}
        check_states = {check.status for check in integration if check.ac_id in required}
        multi_repo = len(record.plan.repositories) > 1
        all_repo_ids = [r.repo_id for r in record.plan.repositories]
        expected_versions = {rid: versions[rid] for rid in all_repo_ids if rid in versions}
        repo_branches = {
            r.repo_id: r.branch for r in repos if r.branch
        }
        review_state = record.integration_review
        all_repos_verified = multi_repo and len(expected_versions) == len(all_repo_ids) and repo_states == {"COMPLETED"}
        legacy_all_passed = bool(check_states) and check_states == {"passed"}
        manual_feedbacks = [fb for fb in review_state.feedbacks if fb.source != "e2e"]
        open_feedback = next(
            (fb for fb in review_state.feedbacks if fb.status == "triaged"),
            None,
        )
        dispatched_feedback = next(
            (fb for fb in review_state.feedbacks if fb.status == "dispatched"),
            None,
        )
        open_manual_feedback = next(
            (fb for fb in manual_feedbacks if fb.status == "triaged"),
            None,
        )
        dispatched_manual_feedback = next(
            (fb for fb in manual_feedbacks if fb.status == "dispatched"),
            None,
        )
        if not multi_repo:
            if dispatched_feedback is not None and repo_states != {"COMPLETED"}:
                cross_status = "fixing"
            elif open_feedback is not None and open_feedback.versions == expected_versions:
                cross_status = "issue_open"
            elif dispatched_feedback is not None:
                cross_status = "stale"
            else:
                cross_status = "not_applicable"
        elif not all_repos_verified:
            cross_status = (
                "fixing"
                if (dispatched_manual_feedback is not None or dispatched_feedback is not None)
                else "waiting_repos"
            )
        elif review_state.approval is not None:
            if review_state.approval.versions == expected_versions:
                cross_status = "passed"
            else:
                cross_status = "stale"
        elif open_manual_feedback is not None and open_manual_feedback.versions == expected_versions:
            cross_status = "issue_open"
        elif legacy_all_passed and not manual_feedbacks:
            cross_status = "passed"
        elif dispatched_manual_feedback is not None:
            cross_status = "stale"
        elif "stale" in check_states:
            cross_status = "stale"
        else:
            cross_status = "pending"

        cross_repo_integration = CrossRepoIntegrationSummary(
            required=multi_repo,
            ready=all_repos_verified,
            status=cross_status,
            expected_versions=expected_versions,
            repo_branches=repo_branches,
            approval=review_state.approval,
            feedbacks=list(review_state.feedbacks),
        )

        e2e_enabled = bool(
            record.plan.e2e_test_plan is not None and record.plan.e2e_test_plan.enabled
        )
        if e2e_enabled:
            e2e_snapshot, e2e_repos_ready = self._resolve_e2e_snapshot(record, repos)
            e2e_runs = self.store.list_e2e_runs(record.requirement_id)
            e2e_waivers = self.store.list_e2e_waivers(record.requirement_id)
        else:
            e2e_snapshot, e2e_repos_ready = None, False
            e2e_runs, e2e_waivers = [], []
        e2e_acceptance = evaluate_e2e_acceptance(
            record.plan.e2e_test_plan,
            e2e_snapshot,
            e2e_runs,
            e2e_waivers,
            repos_ready=e2e_repos_ready,
            requirement_id=record.requirement_id,
        )
        e2e_blocked = e2e_acceptance.enabled and e2e_acceptance.status in {
            "failed",
            "error",
            "canceled",
            "timed_out",
            "interrupted",
        }
        e2e_stale = e2e_acceptance.enabled and e2e_acceptance.status == "stale"
        e2e_pending = e2e_acceptance.enabled and e2e_acceptance.status in {
            "waiting_repos",
            "pending",
            "running",
        }

        if (
            record.dispatch_error
            or repo_states
            & {
                "ESCALATED",
                "FAILED",
                "CANCELED",
                "CANCEL_PENDING_CLEANUP",
                "STALE",
                "UNAVAILABLE",
            }
            or "failed" in check_states
            or (multi_repo and cross_status == "issue_open")
            or e2e_blocked
        ):
            state = "blocked"
        elif "PAUSED_HITL" in repo_states:
            state = "waiting"
        elif repo_states == {"pending"}:
            state = "ready"
        elif repo_states != {"COMPLETED"}:
            state = "running"
        elif record.external_drift or (multi_repo and cross_status == "stale") or "stale" in check_states or e2e_stale:
            state = "retest"
        elif cross_status == "pending" or (check_states - {"passed"}) or e2e_pending:
            state = "integration"
        else:
            state = "accepted"
        return RequirementStatus(
            requirement=record,
            status=state,
            prd_markdown=prd_markdown,
            repositories=repos,
            integration=integration,
            cross_repo_integration=cross_repo_integration,
            e2e_acceptance=e2e_acceptance,
        )

    def list_summaries(self) -> list[RequirementSummary]:
        project_names = {p.project_id: p.name for p in self.store.projects()}
        return [self._summarize(record, project_names) for record in self.store.list()]

    def _summarize(
        self, record: RequirementRecord, project_names: dict[str, str]
    ) -> RequirementSummary:
        snap = self._status_for_record(record)
        writable = [r for r in snap.repositories if r.status != "reference"]
        repo_ids = [r.repo_id for r in writable] if writable else [c.repo_id for c in record.candidates]

        if snap.status == "draft":
            stage_states = {"stage1": "PAUSED_HITL" if record.plan else "RUNNING", "stage2": "PENDING", "stage3": "PENDING"}
            current_stage = "stage1"
            unresolved = sum(1 for c in (record.plan.clarifications if record.plan else []) if not c.decision.strip())
            if not record.plan:
                next_action = "待分析资料与规划"
            elif unresolved:
                next_action = f"{unresolved} 项澄清待确认"
            elif not record.td_markdown.strip():
                next_action = "待生成技术设计 (TD)"
            else:
                next_action = "待批准 PRD 与 TD"
        else:
            s2_statuses = []
            s3_statuses = []
            for r in writable:
                if r.status == "COMPLETED":
                    s2_statuses.append("COMPLETED")
                    s3_statuses.append("COMPLETED")
                elif r.status == "STALE":
                    s2_statuses.append("COMPLETED")
                    s3_statuses.append("PENDING_REVERIFY")
                elif r.status in ("pending", "INIT"):
                    s2_statuses.append("PENDING")
                    s3_statuses.append("PENDING")
                elif record.entry_mode == "verify" or r.current_stage == "stage3":
                    s2_statuses.append("COMPLETED")
                    s3_statuses.append(r.status)
                else:
                    s2_statuses.append(r.status)
                    s3_statuses.append("PENDING")

            def _agg(states: list[str]) -> str:
                if not states:
                    return "PENDING"
                if any(s in ("ESCALATED", "FAILED", "UNAVAILABLE") for s in states):
                    return "ESCALATED"
                if any(s in ("PAUSED_HITL", "PENDING_REVERIFY", "CANCEL_PENDING_CLEANUP") for s in states):
                    return "PAUSED_HITL"
                if all(s == "COMPLETED" for s in states):
                    return "COMPLETED"
                if any(s in ("RUNNING", "MERGING", "COMPLETED") for s in states):
                    return "RUNNING"
                return "PENDING"

            s2_state = "SKIPPED" if record.entry_mode == "verify" else _agg(s2_statuses)
            s3_state = _agg(s3_statuses)
            if (
                any(c.status == "failed" for c in snap.integration)
                or snap.cross_repo_integration.status == "issue_open"
            ):
                s3_state = "FAILED"
            elif (
                snap.cross_repo_integration.status in ("pending", "stale")
                or any(c.status in ("pending", "stale") for c in snap.integration)
            ):
                s3_state = "PAUSED_HITL"
            elif snap.status == "accepted":
                s3_state = "COMPLETED"
            s1_state = "COMPLETED" if record.entry_mode == "standard" else "SKIPPED"
            stage_states = {"stage1": s1_state, "stage2": s2_state, "stage3": s3_state}

            if record.entry_mode == "verify" or s2_state == "COMPLETED":
                current_stage = "stage3"
            else:
                current_stage = "stage2"

            paused_repo = next((r for r in writable if r.status == "PAUSED_HITL"), None)
            stale_repo = next((r for r in writable if r.status == "STALE"), None)
            blocked_repo = next(
                (r for r in writable if r.status in ("ESCALATED", "FAILED", "UNAVAILABLE", "CANCEL_PENDING_CLEANUP")),
                None,
            )
            failed_checks = [c for c in snap.integration if c.status == "failed"]

            if record.dispatch_error:
                next_action = "调度出错待处理"
            elif blocked_repo:
                next_action = f"{blocked_repo.repo_id} 需要处理"
            elif stale_repo:
                next_action = f"{stale_repo.repo_id} 报告过期待复验"
            elif failed_checks or snap.cross_repo_integration.status == "issue_open":
                next_action = (
                    "跨仓联调待确认修复"
                    if snap.cross_repo_integration.status == "issue_open"
                    else f"{len(failed_checks)} 项跨仓联调失败"
                )
            elif paused_repo:
                next_action = f"{paused_repo.repo_id} 待人工审批"
            elif snap.status == "ready":
                next_action = "待开始执行"
            elif snap.status == "running":
                running_repos = [r.repo_id for r in writable if r.status in ("RUNNING", "MERGING", "INIT")]
                next_action = f"{', '.join(running_repos[:2])} 执行中" if running_repos else "各仓执行中"
            elif snap.e2e_acceptance.enabled and snap.e2e_acceptance.status in {
                "failed",
                "error",
                "canceled",
                "timed_out",
                "interrupted",
            }:
                next_action = "E2E 验收未通过"
            elif snap.status == "retest":
                next_action = (
                    "E2E 验收过期待复验"
                    if snap.e2e_acceptance.enabled and snap.e2e_acceptance.status == "stale"
                    else "跨仓联调待复验"
                )
            elif snap.status == "integration":
                if snap.e2e_acceptance.enabled and snap.e2e_acceptance.status == "running":
                    next_action = "E2E 验收执行中"
                elif snap.e2e_acceptance.enabled and snap.e2e_acceptance.status == "pending":
                    next_action = "待完成 E2E 验收"
                else:
                    next_action = "待跨仓联调验收"
            else:
                next_action = "已完成验收"

        return RequirementSummary(
            tasks=writable,
            requirement_id=record.requirement_id,
            title=record.title,
            project_id=record.project_id,
            project_name=project_names.get(record.project_id, record.project_id),
            entry_mode=record.entry_mode,
            version=record.version,
            created_at=record.created_at,
            approved_at=record.approved_at,
            status=snap.status,
            current_stage=current_stage,
            stage_states=stage_states,
            next_action=next_action,
            repo_ids=repo_ids,
            writable_count=len(writable) if writable else len(record.candidates),
            run_ids=record.run_ids,
            e2e_status=snap.e2e_acceptance.status,
        )
