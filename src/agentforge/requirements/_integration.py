"""Cross-repository integration acceptance, AI root-cause triage, and targeted fix dispatch."""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from agentforge.adapters.base import ExitReason, TaskDelegation
from agentforge.adapters.runner import InvocationRunner
from agentforge.config.loader import build_role_resolver
from agentforge.contracts.base import to_strict_json_schema
from agentforge.e2e.models import E2eAcceptanceSnapshot
from agentforge.e2e.snapshot import snapshots_match
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.lock import RunLockBusyError, inspect_run_lock
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.store import EventLog, SqliteStateStore, new_id, utc_now_iso
from agentforge.prompts.analyst import build_integration_triage_prompt
from agentforge.requirements.models import (
    EvidenceAttachment,
    IntegrationApprovalRecord,
    IntegrationFeedbackRecord,
    IntegrationTriagePayload,
    RequirementRecord,
    RequirementStatus,
)
from agentforge.requirements.prd import render_enterprise_prd
from agentforge.requirements.sources import store_feedback_attachments


class RequirementIntegrationMixin:
    def _require_multi_repo_ready(
        self, snapshot: RequirementStatus, *, allow_single_repo: bool = False
    ) -> tuple[dict[str, str], list[str], list[str]]:
        plan = snapshot.requirement.plan
        if plan is None or not snapshot.requirement.approved_at:
            raise ValueError("当前需求尚未批准方案，无法执行联调反馈操作。")
        if not allow_single_repo and len(plan.repositories) <= 1:
            raise ValueError("当前为单仓库需求，无需跨仓联调。")
        versions = {
            repo.repo_id: repo.verified_commit_sha
            for repo in snapshot.repositories
            if repo.verified_commit_sha
        }
        missing = [r.repo_id for r in plan.repositories if r.repo_id not in versions]
        if missing:
            raise ValueError(f"请等待以下仓库完成仓内验收后再进行跨仓联调：{', '.join(missing)}")
        writable = [r.repo_id for r in plan.repositories if r.role == "write"]
        references = [r.repo_id for r in plan.repositories if r.role == "reference"]
        return versions, writable, references

    def approve_integration(self, requirement_id: str, note: str = "") -> RequirementStatus:
        snapshot = self.status(requirement_id)
        versions, _, _ = self._require_multi_repo_ready(snapshot)
        approval = IntegrationApprovalRecord(
            versions=versions,
            note=note.strip(),
            approved_at=utc_now_iso(),
        )

        def _apply(row: RequirementRecord) -> None:
            row.integration_review.approval = approval
            for fb in row.integration_review.feedbacks:
                if fb.source != "e2e" and fb.status in ("triaged", "dispatched"):
                    fb.status = "resolved"

        self.store.update(requirement_id, _apply)
        self._event_log(requirement_id).append(
            "requirement.integration_approved",
            step_key="R-IntegrationApprove",
            payload={
                "stage": "stage3",
                "versions": versions,
                "message": "跨仓联调验收已确认通过，需求已可合入交付",
            },
        )
        return self.status(requirement_id)

    def dismiss_integration_feedback(
        self, requirement_id: str, feedback_id: str
    ) -> RequirementStatus:
        found = False

        def _apply(row: RequirementRecord) -> None:
            nonlocal found
            for fb in row.integration_review.feedbacks:
                if fb.feedback_id == feedback_id:
                    fb.status = "dismissed"
                    found = True
                    break

        self.store.update(requirement_id, _apply)
        if not found:
            raise KeyError(f"Integration feedback not found: {feedback_id}")
        self._event_log(requirement_id).append(
            "requirement.integration_feedback_dismissed",
            step_key=f"R-IntegrationDismiss:{feedback_id}",
            payload={
                "stage": "stage3",
                "feedback_id": feedback_id,
                "message": f"已忽略联调反馈 {feedback_id}",
            },
        )
        return self.status(requirement_id)

    async def submit_integration_feedback(
        self,
        requirement_id: str,
        description: str,
        logs: str = "",
        images: Sequence[tuple[str, bytes]] = (),
        *,
        allow_single_repo: bool = False,
        feedback_id: str | None = None,
        source: Literal["manual", "integration", "e2e"] = "integration",
        e2e_run_id: str | None = None,
        e2e_snapshot: E2eAcceptanceSnapshot | None = None,
    ) -> RequirementStatus:
        clean_desc = description.strip()
        if not clean_desc:
            raise ValueError("请填写联调发现的问题现象。")
        snapshot = self.status(requirement_id)
        versions, writable, references = self._require_multi_repo_ready(
            snapshot, allow_single_repo=allow_single_repo
        )
        record = snapshot.requirement
        plan = record.plan
        assert plan is not None

        attachments = [
            EvidenceAttachment.model_validate(item)
            for item in store_feedback_attachments(self.store.root, list(images))
        ]
        feedback_id = (feedback_id or "").strip() or new_id("ifb")
        event_log = self._event_log(requirement_id)
        event_log.append(
            "requirement.integration_triage_started",
            step_key=f"R-IntegrationTriage:{feedback_id}",
            payload={
                "stage": "stage3",
                "feedback_id": feedback_id,
                "message": "收到跨仓联调问题反馈，正在执行只读跨仓根因分诊…",
            },
        )

        triage: IntegrationTriagePayload | None = None
        triage_error: str | None = None
        try:
            triage = await self._run_integration_triage(
                record=record,
                versions=versions,
                writable=writable,
                references=references,
                description=clean_desc,
                logs=logs.strip(),
                attachments=attachments,
                feedback_id=feedback_id,
                event_log=event_log,
            )
        except (ValueError, KeyError, OSError, RuntimeError) as exc:
            triage_error = str(exc)

        fb_record = IntegrationFeedbackRecord(
            feedback_id=feedback_id,
            source=source,
            e2e_run_id=e2e_run_id,
            e2e_snapshot=e2e_snapshot,
            versions=versions,
            description=clean_desc,
            logs=redact_text(logs.strip())[:16000] if logs.strip() else "",
            attachments=attachments,
            created_at=utc_now_iso(),
            triage=triage,
            triaged_at=utc_now_iso() if triage is not None else None,
            triage_error=triage_error,
            status="triaged",
        )

        def _save(row: RequirementRecord) -> None:
            if source != "e2e":
                row.integration_review.approval = None
            row.integration_review.feedbacks.insert(0, fb_record)

        self.store.update(requirement_id, _save)
        event_log.append(
            "requirement.integration_triage_completed",
            step_key=f"R-IntegrationTriage:{feedback_id}",
            payload={
                "stage": "stage3",
                "feedback_id": feedback_id,
                "classification": triage.classification if triage else None,
                "affected_repos": triage.affected_repos if triage else [],
                "error": triage_error,
                "message": (
                    f"跨仓根因分诊完成：{triage.root_cause_summary[:120]}"
                    if triage
                    else f"跨仓根因分诊失败：{triage_error}"
                ),
            },
        )
        return self.status(requirement_id)

    async def _run_integration_triage(
        self,
        *,
        record: RequirementRecord,
        versions: dict[str, str],
        writable: list[str],
        references: list[str],
        description: str,
        logs: str,
        attachments: list[EvidenceAttachment],
        feedback_id: str,
        event_log: EventLog,
    ) -> IntegrationTriagePayload:
        repositories = self._frozen_repositories(record)
        candidates_by_id = {c.repo_id: c for c in record.candidates}
        project_override = self._project_agent_override(record.project_id)
        role_resolver = build_role_resolver(None, project_agent_override=project_override)
        resolved_role = role_resolver.resolve("reviewer")
        adapter = self.workflow.adapter_factory(resolved_role.cli)

        diff_sections: list[str] = []
        for repo_id in writable:
            base_sha = candidates_by_id[repo_id].base_commit_sha
            head_sha = versions[repo_id]
            try:
                git = GitManager(repositories[repo_id].path)
                diff_text = git.unified_diff(base_sha, head_sha, repositories[repo_id].path)
                if diff_text.strip():
                    diff_sections.append(f"### {repo_id} ({base_sha[:8]}..{head_sha[:8]})\n{diff_text[:5000]}")
            except Exception:
                diff_sections.append(f"### {repo_id} ({base_sha[:8]}..{head_sha[:8]})\n（无法生成 Diff，请直接查阅 repos/{repo_id} 源码）")

        plan_store = SqliteStateStore(self.store.db_path)
        runner = InvocationRunner(
            plan_store,
            self.store.root / "analysis",
            record.requirement_id,
            event_log=event_log,
        )
        with tempfile.TemporaryDirectory(prefix="af-int-triage-") as temp:
            workspace = Path(temp)
            subprocess.run(["git", "-C", str(workspace), "init", "--quiet"], check=True)
            if record.plan is not None:
                (workspace / "prd.md").write_text(
                    render_enterprise_prd(record, record.plan), encoding="utf-8"
                )
            if record.td_markdown.strip():
                (workspace / "td.md").write_text(record.td_markdown, encoding="utf-8")

            repos_dir = workspace / "repos"
            repos_dir.mkdir()
            for repo_id, sha in versions.items():
                self._export_commit(repositories[repo_id].path, sha, repos_dir / repo_id, read_only=True)

            raw_dir = self.store.root / "sources"
            image_paths: list[Path] = []
            image_hints: list[str] = []
            if attachments:
                img_dir = workspace / "feedback_images"
                img_dir.mkdir()
                for idx, att in enumerate(attachments, start=1):
                    src_file = raw_dir / att.sha256
                    if not src_file.is_file():
                        continue
                    ext = Path(att.name).suffix or ".png"
                    dst = img_dir / f"img_{idx}{ext}"
                    dst.write_bytes(src_file.read_bytes())
                    image_paths.append(dst)
                    image_hints.append(f"- `feedback_images/img_{idx}{ext}`（{att.name}）")

            assembled = build_integration_triage_prompt(
                record.title,
                writable_repos=writable,
                reference_repos=references,
                feedback_description=description,
                feedback_logs=logs,
                repo_diffs_summary="\n\n".join(diff_sections),
                image_hint=(
                    "用户附带的联调问题截图（请直接查看图片）：\n" + "\n".join(image_hints)
                    if image_hints
                    else ""
                ),
                role=resolved_role,
            )
            delegation = TaskDelegation(
                run_id=record.requirement_id,
                cycle=record.version,
                step_key=f"R-IntegrationTriage:{feedback_id}",
                mode="read_only",
                objective="Diagnose cross-repository integration failure and propose targeted repo fix plans",
                prompt=assembled.render(),
                workspace_path=workspace,
                workspace_commit_sha=record.candidates[0].base_commit_sha,
                output_dir=workspace,
                role_name=resolved_role.role_name,
                prompt_id=assembled.prompt_id,
                trigger_reason="integration_triage",
                model=resolved_role.model,
                reasoning_effort=resolved_role.reasoning_effort,
                skills_used=[s.name for s in resolved_role.skills],
                allowed_mcps=list(resolved_role.mcps),
                read_only_dirs=resolved_role.read_only_skill_dirs,
                image_paths=image_paths,
                output_schema=to_strict_json_schema(IntegrationTriagePayload),
                timeout_sec=resolved_role.timeout_sec,
                max_budget_usd=resolved_role.max_budget_usd,
            )
            res = await runner.invoke(adapter, delegation)
            if res.record.exit_reason != ExitReason.SUCCEEDED:
                raise RuntimeError(
                    res.record.error_summary or f"Integration triage failed ({res.record.exit_reason.value})"
                )
            if res.structured_output is None:
                raise RuntimeError("Integration triage did not return structured JSON output.")
            payload = IntegrationTriagePayload.model_validate(res.structured_output)
            valid_repos = set(writable) | set(references)
            writable_set = set(writable)
            sanitized_plans = [
                fp.model_copy(
                    update={"action": "no_change" if fp.repo_id not in writable_set else fp.action}
                )
                for fp in payload.fix_plans
                if fp.repo_id in valid_repos
            ]
            return payload.model_copy(
                update={
                    "affected_repos": [r for r in payload.affected_repos if r in valid_repos],
                    "fix_plans": sanitized_plans,
                }
            )

    async def dispatch_integration_fix(
        self,
        requirement_id: str,
        feedback_id: str,
        *,
        repo_ids: Sequence[str] | None = None,
        custom_instructions: dict[str, str] | None = None,
        sync: bool = False,
    ) -> RequirementStatus:
        record = self.store.get(requirement_id)
        if not record.approved_at or record.plan is None:
            raise ValueError("当前需求尚未批准方案。")
        if record.entry_mode == "verify":
            raise ValueError("独立验收模式不包含实现阶段，无法自动派发代码修复。")

        feedback = next(
            (fb for fb in record.integration_review.feedbacks if fb.feedback_id == feedback_id),
            None,
        )
        if feedback is None:
            raise KeyError(f"Integration feedback not found: {feedback_id}")
        if feedback.source == "e2e":
            status_snap = self.status(requirement_id)
            fb_snap = feedback.e2e_snapshot
            if fb_snap is None and feedback.e2e_run_id:
                try:
                    run_sum, _ = self.store.get_e2e_run(requirement_id, feedback.e2e_run_id)
                    fb_snap = run_sum.snapshot
                except KeyError:
                    fb_snap = None
            current_snap = status_snap.e2e_acceptance.current_snapshot
            if fb_snap is not None:
                if (
                    not status_snap.e2e_acceptance.ready
                    or current_snap is None
                    or not snapshots_match(fb_snap, current_snap)
                ):
                    raise ValueError(
                        "该 E2E 失败反馈对应历史快照版本，与当前受验快照不一致，禁止派发修复。"
                    )
            elif feedback.versions and feedback.versions != status_snap.cross_repo_integration.expected_versions:
                raise ValueError(
                    "该 E2E 失败反馈对应历史代码版本，与当前受验版本不一致，禁止派发修复。"
                )

        writable_set = {r.repo_id for r in record.plan.repositories if r.role == "write"}
        plan_by_repo = {
            fp.repo_id: fp for fp in (feedback.triage.fix_plans if feedback.triage else [])
        }
        if repo_ids is not None:
            targets = [r for r in repo_ids if r in writable_set]
        else:
            targets = [
                fp.repo_id
                for fp in (feedback.triage.fix_plans if feedback.triage else [])
                if fp.action == "fix" and fp.repo_id in writable_set
            ]
        if not targets:
            raise ValueError("未指定需要自动修复的可写仓库（若问题位于只读参考仓或环境配置，请先在外部处理）。")

        raw_dir = self.store.root / "sources"
        image_payloads: list[tuple[str, bytes]] = []
        for att in feedback.attachments:
            src = raw_dir / att.sha256
            if src.is_file():
                image_payloads.append((att.name, src.read_bytes()))

        repositories = self._frozen_repositories(record)
        custom_map = custom_instructions or {}
        prepared_targets = []
        for repo_id in targets:
            run_id = record.run_ids.get(repo_id)
            if not run_id:
                raise ValueError(f"仓库 {repo_id} 尚未创建运行实例，无法派发修复。")
            ctrl = self._controller(repositories[repo_id])
            run = ctrl.store.get_run(run_id)
            if run is None:
                raise KeyError(f"Run not found for {repo_id}: {run_id}")
            engine = ctrl._engine_for_run(run)
            insp = inspect_run_lock(engine.run_lock_file(run.run_slug), ctrl.store, run_id)
            if insp.locked:
                raise RunLockBusyError(
                    run_id=run_id, owner_pid=insp.owner_pid, possibly_stuck=insp.possibly_stuck
                )
            integ_dir = engine.git.integration_dir(run.run_slug)
            if not integ_dir.exists():
                raise ValueError(f"仓库 {repo_id} 的集成工作目录不存在，无法自动修复。")
            if not engine.git.is_clean(integ_dir):
                raise ValueError(f"仓库 {repo_id} 的集成工作目录存在未提交修改，请先清理后再派发修复。")
            prepared_targets.append((repo_id, run_id, ctrl, run, engine))

        # Invalidate the current E2E acceptance snapshot before the first repository state mutation.
        def _bump_e2e_revision(row: RequirementRecord) -> None:
            row.e2e_snapshot_revision += 1

        self.store.update(requirement_id, _bump_e2e_revision)

        for repo_id, run_id, ctrl, run, engine in prepared_targets:
            saved_images = ctrl._save_feedback_images(run, image_payloads)
            fp = plan_by_repo.get(repo_id)
            repo_instruction = (
                custom_map.get(repo_id, "").strip()
                or (fp.instructions.strip() if fp and fp.instructions.strip() else "")
                or (fp.summary.strip() if fp else "")
            )
            brief_parts = ["跨仓联调验收发现问题，请针对本仓库进行增量修复并补齐对应测试："]
            if feedback.triage:
                brief_parts.append(f"跨仓根因诊断：{feedback.triage.root_cause_summary}")
            if repo_instruction:
                brief_parts.append(f"本仓定向修复要求：\n{repo_instruction}")
            brief_parts.append(f"用户联调反馈现象：\n{feedback.description}")
            if feedback.logs.strip():
                brief_parts.append(f"报错日志 / 接口响应：\n{feedback.logs[:4000]}")
            if saved_images:
                brief_parts.append(
                    "联调问题截图（请直接查看图片）：\n"
                    + "\n".join(f"- {p}" for p in saved_images)
                )
            brief = "\n\n".join(brief_parts)

            new_cycle = run.current_cycle + 1
            ctrl.store.update_run(
                run_id,
                status="INIT",
                current_cycle=new_cycle,
                current_stage="stage2",
                current_step="integration_fix",
                verified_commit_sha=None,
                pause_reason=None,
                pause_context={},
            )
            EventLog(engine.event_log_path(run.run_slug), run_id=run_id).append(
                "run.integration_fix_started",
                payload={"cycle": new_cycle, "feedback_id": feedback_id},
            )
            extra = {"plan_reject_feedback": brief}
            if sync:
                await ctrl.execute_run(run_id, extra_state=extra, proceed_from_hitl=True)
            else:
                ctrl.launch_background(run_id, extra_state=extra, proceed_from_hitl=True)

        def _mark_dispatched(row: RequirementRecord) -> None:
            if feedback.source != "e2e":
                row.integration_review.approval = None
            for fb in row.integration_review.feedbacks:
                if fb.feedback_id == feedback_id:
                    fb.status = "dispatched"
                    fb.dispatched_repos = list(targets)
                    fb.dispatched_at = utc_now_iso()
                    break

        self.store.update(requirement_id, _mark_dispatched)
        self._event_log(requirement_id).append(
            "requirement.integration_fix_dispatched",
            step_key=f"R-IntegrationFix:{feedback_id}",
            payload={
                "stage": "stage3",
                "feedback_id": feedback_id,
                "repos": list(targets),
                "message": f"已按跨仓分诊方案向 {', '.join(targets)} 派发增量修复",
            },
        )
        return self.status(requirement_id)
