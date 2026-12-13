"""Requirement progress snapshots, status projection, and summaries."""

from __future__ import annotations

import tempfile
from pathlib import Path

from agentforge.control.resolver import make_project_id
from agentforge.requirements.models import (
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
            except (KeyError, OSError) as exc:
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
        ):
            state = "blocked"
        elif "PAUSED_HITL" in repo_states:
            state = "waiting"
        elif repo_states == {"pending"}:
            state = "ready"
        elif repo_states != {"COMPLETED"}:
            state = "running"
        elif "stale" in check_states:
            state = "retest"
        elif check_states - {"passed"}:
            state = "integration"
        else:
            state = "accepted"
        return RequirementStatus(
            requirement=record,
            status=state,
            prd_markdown=prd_markdown,
            repositories=repos,
            integration=integration,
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
            if snap.status == "accepted":
                s3_state = "COMPLETED"
            elif snap.status in ("integration", "retest"):
                s3_state = "PAUSED_HITL"
            elif any(c.status == "failed" for c in snap.integration):
                s3_state = "FAILED"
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
            stale_checks = [c for c in snap.integration if c.status == "stale"]
            pending_checks = [c for c in snap.integration if c.status == "pending"]

            if record.dispatch_error:
                next_action = "调度出错待处理"
            elif blocked_repo:
                next_action = f"{blocked_repo.repo_id} 需要处理"
            elif stale_repo:
                next_action = f"{stale_repo.repo_id} 报告过期待复验"
            elif failed_checks:
                next_action = f"{len(failed_checks)} 项跨仓联调失败"
            elif paused_repo:
                next_action = f"{paused_repo.repo_id} 待人工审批"
            elif snap.status == "ready":
                next_action = "待开始执行"
            elif snap.status == "running":
                running_repos = [r.repo_id for r in writable if r.status in ("RUNNING", "MERGING", "INIT")]
                next_action = f"{', '.join(running_repos[:2])} 执行中" if running_repos else "各仓执行中"
            elif snap.status == "retest":
                next_action = f"{len(stale_checks)} 项跨仓联调待复验"
            elif snap.status == "integration":
                next_action = f"{len(pending_checks)} 项跨仓联调待验证"
            else:
                next_action = "已完成验收"

        return RequirementSummary(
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
        )
