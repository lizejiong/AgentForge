"""E2E acceptance execution, report ingestion, artifact serving, failure feedback, and controlled waiver management."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Literal

from agentforge.e2e.acceptance import is_report_execution_complete
from agentforge.e2e.config import ProjectE2eConfig
from agentforge.e2e.models import (
    E2eAcceptanceSnapshot,
    E2eReportSummaryV1,
    E2eRunStatus,
    E2eRunSummary,
    E2eWaiverRecord,
)
from agentforge.e2e.snapshot import build_acceptance_snapshot
from agentforge.kernel.store import new_id
from agentforge.requirements._e2e_exec import RequirementE2eExecMixin
from agentforge.requirements.models import (
    BusinessProject,
    RepositoryProgress,
    RequirementRecord,
    RequirementStatus,
)


def compute_import_digest(
    report: E2eReportSummaryV1,
    *,
    purpose: Literal["acceptance", "diagnostic"],
) -> str:
    """Compute a deterministic SHA-256 digest of an imported E2E report and purpose."""
    payload = {
        "report": report.model_dump(mode="json"),
        "purpose": purpose,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()



class RequirementE2eMixin(RequirementE2eExecMixin):
    def _resolve_e2e_snapshot(
        self,
        record: RequirementRecord,
        repos: Sequence[RepositoryProgress],
    ) -> tuple[E2eAcceptanceSnapshot | None, bool]:
        plan = record.plan
        if plan is None or plan.e2e_test_plan is None or not plan.e2e_test_plan.enabled:
            return None, False
        if not record.approved_at:
            return None, False

        versions = {
            repo.repo_id: repo.verified_commit_sha
            for repo in repos
            if repo.verified_commit_sha
        }
        all_repo_ids = [r.repo_id for r in plan.repositories]
        repo_states = {repo.status for repo in repos if repo.status != "reference"}
        repos_ready = len(versions) == len(all_repo_ids) and (
            not repo_states or repo_states == {"COMPLETED"}
        )
        if not repos_ready:
            return None, False

        snapshot = build_acceptance_snapshot(
            versions,
            plan.e2e_test_plan,
            revision=record.e2e_snapshot_revision,
        )
        return snapshot.model_copy(update=self._test_snapshot_fields(record)), True

    def _project_e2e_config(self, project_id: str) -> ProjectE2eConfig | None:
        try:
            return self.store.get_project(project_id).e2e_config
        except KeyError:
            return None

    def save_project_e2e_config(
        self, project_id: str, config: ProjectE2eConfig
    ) -> BusinessProject:
        project = self.store.get_project(project_id)
        updated = project.model_copy(update={"e2e_config": config})
        return self.store.save_project(updated)

    def _auto_resolve_e2e_feedbacks_if_passed(
        self,
        requirement_id: str,
        *,
        triggering_run: E2eRunSummary,
    ) -> None:
        if triggering_run.purpose != "acceptance" or triggering_run.status != "passed":
            return
        snap = self.status(requirement_id)
        if not (snap.e2e_acceptance.enabled and snap.e2e_acceptance.status == "passed"):
            return
        latest = snap.e2e_acceptance.latest_acceptance_run
        if latest is None or latest.e2e_run_id != triggering_run.e2e_run_id:
            return
        verify_ts = triggering_run.finished_at or triggering_run.started_at
        runs_by_id = {r.e2e_run_id: r for r in self.store.list_e2e_runs(requirement_id)}
        resolved_ids: list[str] = []

        def _is_covered(fb: object) -> bool:
            if getattr(fb, "source", None) != "e2e" or getattr(fb, "status", None) not in (
                "triaged",
                "dispatched",
            ):
                return False
            fb_run_id = getattr(fb, "e2e_run_id", None)
            if fb_run_id == triggering_run.e2e_run_id:
                return False
            if fb_run_id and fb_run_id in runs_by_id:
                if runs_by_id[fb_run_id].sequence >= triggering_run.sequence:
                    return False
            created_raw = getattr(fb, "created_at", "")
            if created_raw:
                try:
                    fb_ts = datetime.fromisoformat(created_raw)
                    if fb_ts.tzinfo is None:
                        fb_ts = fb_ts.replace(tzinfo=timezone.utc)
                    if fb_ts > verify_ts:
                        return False
                except ValueError:
                    pass
            return True

        def _apply(row: RequirementRecord) -> None:
            for fb in row.integration_review.feedbacks:
                if _is_covered(fb):
                    fb.status = "resolved"
                    resolved_ids.append(fb.feedback_id)

        self.store.update(requirement_id, _apply)
        if resolved_ids:
            self._event_log(requirement_id).append(
                "requirement.e2e_feedback_auto_resolved",
                step_key=f"R-E2EResolve:{triggering_run.e2e_run_id}:{resolved_ids[0]}",
                payload={
                    "stage": "stage3",
                    "e2e_run_id": triggering_run.e2e_run_id,
                    "feedback_ids": resolved_ids,
                    "message": f"正式 E2E 复验通过（{triggering_run.e2e_run_id}），已自动关闭 {len(resolved_ids)} 条 E2E 修复反馈",
                },
            )

    def e2e_overview(self, requirement_id: str) -> dict:
        status = self.status(requirement_id)
        if not status.e2e_acceptance.enabled:
            runs = []
            waivers = []
        else:
            runs = self.store.list_e2e_runs(requirement_id)
            waivers = self.store.list_e2e_waivers(requirement_id)
        proj_cfg = self._project_e2e_config(status.requirement.project_id)
        return {
            "requirement_id": requirement_id,
            "acceptance": status.e2e_acceptance.model_dump(mode="json"),
            "runs": [r.model_dump(mode="json") for r in runs],
            "waivers": [w.model_dump(mode="json") for w in waivers],
            "project_e2e_config": proj_cfg.model_dump(mode="json") if proj_cfg is not None else None,
        }

    def get_e2e_run_detail(self, requirement_id: str, e2e_run_id: str) -> dict:
        self.store.get(requirement_id)
        summary, detail = self.store.get_e2e_run(requirement_id, e2e_run_id)
        return {
            "summary": summary.model_dump(mode="json"),
            "detail": detail.model_dump(mode="json") if detail is not None else None,
            "artifacts": self.list_e2e_run_artifacts(requirement_id, e2e_run_id),
        }


    def import_e2e_report(
        self,
        requirement_id: str,
        report: E2eReportSummaryV1,
        *,
        purpose: Literal["acceptance", "diagnostic"] = "acceptance",
        environment_confirmed: bool = False,
    ) -> RequirementStatus:
        record = self.store.get(requirement_id)
        if not record.approved_at or record.plan is None:
            raise ValueError("当前需求尚未批准方案，无法导入 E2E 验收报告。")
        project = next((item for item in self.store.projects() if item.project_id == record.project_id), None)
        if purpose == "acceptance" and project and any(res.test for res in project.external_resources.resources.values()):
            raise ValueError("Run formal E2E through AgentForge to capture the governed test environment")
        if report.requirement_id != requirement_id:
            raise ValueError(
                f"报告归属需求（{report.requirement_id}）与目标需求（{requirement_id}）不一致。"
            )

        e2e_plan = record.plan.e2e_test_plan
        # Preserve original report identity strictly; never substitute current_snapshot or target_repo_id.
        resolved_repo_id = (report.repo_id or "").strip()
        original_snapshot = report.snapshot
        resolved_scope = report.scope or "req"
        resolved_base_url = (report.base_url or "").strip()
        resolved_auth_mode = report.auth_mode or "none"

        execution_complete = is_report_execution_complete(report)
        if report.execution_status == "interrupted":
            run_status: E2eRunStatus = "interrupted"
            execution_complete = False
        elif report.counts.error > 0:
            run_status = "error"
        elif report.counts.failed > 0:
            run_status = "failed"
        else:
            run_status = "passed"

        required_ids = (
            e2e_plan.required_case_ids if (e2e_plan is not None and e2e_plan.enabled) else []
        )
        case_map = {c.case_id: c for c in report.cases}
        matched_required = [cid for cid in required_ids if cid in case_map]
        missing_required = [cid for cid in required_ids if cid not in case_map]
        skipped_required = [
            cid for cid in matched_required if case_map[cid].status == "skipped"
        ]
        required_all_passed = (
            bool(required_ids)
            and not missing_required
            and not skipped_required
            and all(case_map[cid].status == "passed" for cid in matched_required)
        )

        if run_status == "interrupted" and execution_complete:
            execution_complete = False

        import_digest = compute_import_digest(
            report,
            purpose=purpose,
        )

        summary = E2eRunSummary(
            e2e_run_id=report.e2e_run_id,
            sequence=1,  # Atomically assigned inside store.ingest_e2e_run(...)
            requirement_id=requirement_id,
            repo_id=resolved_repo_id,
            purpose=purpose,
            origin="imported",
            scope=resolved_scope,
            base_url=resolved_base_url,
            auth_mode=resolved_auth_mode,
            status=run_status,
            counts=report.counts,
            duration_ms=report.duration_ms,
            snapshot=original_snapshot,
            environment_confirmed=environment_confirmed,
            execution_complete=execution_complete,
            planned_case_count=report.planned_case_count,
            matched_required_case_ids=matched_required,
            missing_required_case_ids=missing_required,
            skipped_required_case_ids=skipped_required,
            required_all_passed=required_all_passed,
            import_digest=import_digest,
            started_at=report.started_at,
            finished_at=report.finished_at,
        )
        saved_summary, created = self.store.ingest_e2e_run(summary, report.cases)
        if created:
            self._event_log(requirement_id).append(
                "requirement.e2e_run_recorded",
                step_key=f"R-E2E:{saved_summary.e2e_run_id}",
                payload={
                    "stage": "stage3",
                    "e2e_run_id": saved_summary.e2e_run_id,
                    "sequence": saved_summary.sequence,
                    "purpose": saved_summary.purpose,
                    "status": saved_summary.status,
                    "execution_complete": saved_summary.execution_complete,
                    "message": f"已记录 E2E 运行 {saved_summary.e2e_run_id}（#{saved_summary.sequence}，{saved_summary.status}）",
                },
            )
        if created and saved_summary.purpose == "acceptance" and saved_summary.status == "passed":
            self._auto_resolve_e2e_feedbacks_if_passed(requirement_id, triggering_run=saved_summary)
        return self.status(requirement_id)

    def confirm_e2e_run_environment(self, requirement_id: str, e2e_run_id: str) -> RequirementStatus:
        updated, changed = self.store.confirm_e2e_run_environment(requirement_id, e2e_run_id)
        if changed:
            self._event_log(requirement_id).append(
                "requirement.e2e_environment_confirmed",
                step_key=f"R-E2EEnv:{updated.e2e_run_id}",
                payload={
                    "stage": "stage3",
                    "e2e_run_id": updated.e2e_run_id,
                    "sequence": updated.sequence,
                    "message": f"已确认 E2E 运行 {updated.e2e_run_id}（#{updated.sequence}）的执行环境",
                },
            )
        if changed and updated.purpose == "acceptance" and updated.status == "passed":
            self._auto_resolve_e2e_feedbacks_if_passed(requirement_id, triggering_run=updated)
        return self.status(requirement_id)

    def waive_e2e(self, requirement_id: str, reason: str) -> RequirementStatus:
        clean_reason = reason.strip()
        if not clean_reason:
            raise ValueError("豁免原因不能为空。")
        status_snap = self.status(requirement_id)
        e2e_acc = status_snap.e2e_acceptance
        if not e2e_acc.enabled:
            raise ValueError("当前需求未启用 E2E 验收计划，无需豁免。")
        if not e2e_acc.ready or e2e_acc.current_snapshot is None:
            raise ValueError("请等待相关仓库完成仓内验收并生成当前快照后再申请 E2E 豁免。")

        waiver = E2eWaiverRecord(
            requirement_id=requirement_id,
            waiver_id=new_id("wvr"),
            reason=clean_reason,
            waived_at=datetime.now(timezone.utc),
            snapshot=e2e_acc.current_snapshot,
        )
        self.store.create_e2e_waiver(waiver)
        self._event_log(requirement_id).append(
            "requirement.e2e_waived",
            step_key=f"R-E2EWaive:{waiver.waiver_id}",
            payload={
                "stage": "stage3",
                "waiver_id": waiver.waiver_id,
                "reason": waiver.reason,
                "snapshot_revision": waiver.snapshot.revision,
                "message": f"已为当前快照创建 E2E 受控豁免 {waiver.waiver_id}",
            },
        )
        return self.status(requirement_id)

    def revoke_e2e_waiver(self, requirement_id: str, waiver_id: str) -> RequirementStatus:
        revoked = self.store.revoke_e2e_waiver(
            requirement_id, waiver_id, datetime.now(timezone.utc)
        )
        self._event_log(requirement_id).append(
            "requirement.e2e_waiver_revoked",
            step_key=f"R-E2ERevoke:{waiver_id}",
            payload={
                "stage": "stage3",
                "waiver_id": revoked.waiver_id,
                "message": f"已撤销 E2E 豁免 {revoked.waiver_id}",
            },
        )
        return self.status(requirement_id)

    def bump_e2e_snapshot_revision(self, requirement_id: str) -> RequirementStatus:
        def _bump(row: RequirementRecord) -> None:
            row.e2e_snapshot_revision += 1

        updated = self.store.update(requirement_id, _bump)
        self._event_log(requirement_id).append(
            "requirement.e2e_snapshot_bumped",
            step_key=f"R-E2ERevision:{updated.e2e_snapshot_revision}",
            payload={
                "stage": "stage3",
                "revision": updated.e2e_snapshot_revision,
                "message": f"E2E 验收快照版本已递增至 r{updated.e2e_snapshot_revision}",
            },
        )
        return self.status(requirement_id)
