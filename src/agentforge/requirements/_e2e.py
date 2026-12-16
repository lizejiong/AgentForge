"""E2E acceptance execution, report ingestion, artifact serving, failure feedback, and controlled waiver management."""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import shutil
import subprocess
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from agentforge.e2e.acceptance import is_report_execution_complete
from agentforge.e2e.models import (
    E2eAcceptanceSnapshot,
    E2eCounts,
    E2eReportSummaryV1,
    E2eRunStatus,
    E2eRunSummary,
    E2eWaiverRecord,
)
from agentforge.e2e.runner import E2eRunConfig, cleanup_e2e_artifacts, redact_secrets
from agentforge.e2e.snapshot import build_acceptance_snapshot
from agentforge.kernel.store import new_id
from agentforge.requirements.models import (
    RepositoryProgress,
    RequirementRecord,
    RequirementStatus,
)
from agentforge.requirements.sources import IMAGE_MEDIA_TYPES

_FORBIDDEN_ARTIFACT_NAMES = {"runner.lock", "runner.pid.json"}
_ARTIFACT_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".webm": "video/webm",
    ".mp4": "video/mp4",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
}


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


def _create_e2e_worktree(repo_path: Path, worktree_path: Path, commit_sha: str) -> None:
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    if worktree_path.exists():
        subprocess.run(
            ["git", "-C", str(repo_path), "worktree", "remove", "--force", str(worktree_path)],
            capture_output=True,
            check=False,
        )
        shutil.rmtree(worktree_path, ignore_errors=True)
    res = subprocess.run(
        ["git", "-C", str(repo_path), "worktree", "add", "--detach", str(worktree_path), commit_sha],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"无法为 E2E 运行创建隔离 Git worktree：{res.stderr.strip() or res.stdout.strip()}")


def _remove_e2e_worktree(repo_path: Path, worktree_path: Path) -> None:
    subprocess.run(
        ["git", "-C", str(repo_path), "worktree", "remove", "--force", str(worktree_path)],
        capture_output=True,
        check=False,
    )
    shutil.rmtree(worktree_path, ignore_errors=True)


class RequirementE2eMixin:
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
        return snapshot, True

    def e2e_overview(self, requirement_id: str) -> dict:
        status = self.status(requirement_id)
        if not status.e2e_acceptance.enabled:
            runs = []
            waivers = []
        else:
            runs = self.store.list_e2e_runs(requirement_id)
            waivers = self.store.list_e2e_waivers(requirement_id)
        return {
            "requirement_id": requirement_id,
            "acceptance": status.e2e_acceptance.model_dump(mode="json"),
            "runs": [r.model_dump(mode="json") for r in runs],
            "waivers": [w.model_dump(mode="json") for w in waivers],
        }

    def get_e2e_run_detail(self, requirement_id: str, e2e_run_id: str) -> dict:
        self.store.get(requirement_id)
        summary, detail = self.store.get_e2e_run(requirement_id, e2e_run_id)
        return {
            "summary": summary.model_dump(mode="json"),
            "detail": detail.model_dump(mode="json") if detail is not None else None,
        }

    def resolve_e2e_artifact_path(
        self, requirement_id: str, e2e_run_id: str, artifact_path: str
    ) -> tuple[Path, str, str]:
        """Resolve and validate an E2E artifact path inside report_dir (blocks traversal & forbidden files)."""
        self.store.get(requirement_id)
        summary, _ = self.store.get_e2e_run(requirement_id, e2e_run_id)
        if not summary.report_dir:
            raise KeyError(f"E2E run {e2e_run_id} has no report directory.")
        clean_rel = artifact_path.strip().lstrip("/")
        if not clean_rel or Path(clean_rel).is_absolute():
            raise ValueError("Invalid artifact path.")
        report_root = Path(summary.report_dir).resolve()
        target = (report_root / clean_rel).resolve()
        if not target.is_relative_to(report_root) or target == report_root:
            raise ValueError("Artifact path escapes report directory.")
        if target.name in _FORBIDDEN_ARTIFACT_NAMES:
            raise ValueError(f"Access to internal runner file {target.name!r} is forbidden.")
        if not target.is_file():
            raise KeyError(f"Artifact not found: {clean_rel}")
        ext = target.suffix.lower()
        media_type = (
            _ARTIFACT_MEDIA_TYPES.get(ext)
            or mimetypes.guess_type(target.name)[0]
            or "application/octet-stream"
        )
        return target, media_type, target.name

    def get_e2e_artifact_raw(
        self, requirement_id: str, e2e_run_id: str, artifact_path: str
    ) -> tuple[bytes, str, str]:
        """Safely read an E2E artifact file inside the run's report_dir (blocks path traversal)."""
        target, media_type, filename = self.resolve_e2e_artifact_path(
            requirement_id, e2e_run_id, artifact_path
        )
        return target.read_bytes(), media_type, filename

    async def run_e2e(
        self,
        requirement_id: str,
        *,
        base_url: str,
        purpose: Literal["acceptance", "diagnostic"] = "acceptance",
        scope: Literal["req", "p0", "all"] = "req",
        environment_confirmed: bool = False,
        frontend_service_mode: Literal["external", "managed"] | None = None,
        dev_server_command: list[str] | None = None,
        dev_server_env: dict[str, str] | None = None,
        dev_server_ready_url: str | None = None,
        dev_server_ready_timeout_sec: float = 30.0,
        case_ids: list[str] | None = None,
        tags: list[str] | None = None,
        grep: str = "",
        timeout_sec: float = 600.0,
        env_overrides: dict[str, str] | None = None,
        nodes_module: str | None = None,
        parent_run_id: str | None = None,
        sync: bool = False,
    ) -> tuple[str, E2eRunSummary | None, RequirementStatus]:
        """Trigger a local E2E run (formal acceptance or diagnostic) in an isolated Git worktree."""
        status_snap = self.status(requirement_id)
        record = status_snap.requirement
        if not record.approved_at or record.plan is None:
            raise ValueError("当前需求尚未批准方案，无法触发 E2E 运行。")
        e2e_plan = record.plan.e2e_test_plan
        if e2e_plan is None or not e2e_plan.enabled or not e2e_plan.target_repo_id:
            raise ValueError("当前需求未启用 E2E 验收计划。")

        target_repo_id = e2e_plan.target_repo_id
        required_case_ids = list(e2e_plan.required_case_ids)
        snapshot = status_snap.e2e_acceptance.current_snapshot

        if purpose == "acceptance":
            if not status_snap.e2e_acceptance.ready or snapshot is None:
                raise ValueError("请等待所有关联仓库完成仓内验收并生成有效快照后再执行正式 E2E 验收。")
            if not required_case_ids:
                raise ValueError("正式 E2E 验收必须配置非空必跑用例集合（required_case_ids）。")

        repositories = self._frozen_repositories(record)
        if target_repo_id not in repositories:
            raise KeyError(f"Target E2E repository not found: {target_repo_id}")
        repo_path = Path(repositories[target_repo_id].path).resolve()

        repo_progress = next(
            (r for r in status_snap.repositories if r.repo_id == target_repo_id),
            None,
        )
        candidate = next((c for c in record.candidates if c.repo_id == target_repo_id), None)
        commit_sha = (
            (repo_progress.verified_commit_sha if repo_progress else None)
            or (candidate.base_commit_sha if candidate else None)
        )
        if not commit_sha:
            raise ValueError(f"无法解析目标仓库 {target_repo_id} 的执行版本（commit SHA）。")

        e2e_run_id = new_id("e2e")
        worktree_path = self.store.root / "e2e_worktrees" / requirement_id / e2e_run_id
        output_dir = self.store.root / "e2e_runs" / requirement_id / e2e_run_id
        cache_dir = self.store.root / "e2e_cache" / target_repo_id

        config = E2eRunConfig(
            requirement_id=requirement_id,
            e2e_run_id=e2e_run_id,
            repo_id=target_repo_id,
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=output_dir,
            cache_dir=cache_dir,
            nodes_module=nodes_module,
            purpose=purpose,
            scope=scope,
            base_url=base_url.strip(),
            environment_confirmed=environment_confirmed,
            snapshot=snapshot,
            required_case_ids=required_case_ids,
            parent_run_id=parent_run_id,
            case_ids=list(case_ids or []),
            tags=list(tags or []),
            grep=grep,
            timeout_sec=timeout_sec,
            env_overrides=dict(env_overrides or {}),
            frontend_service_mode=frontend_service_mode,
            dev_server_command=list(dev_server_command) if dev_server_command else None,
            dev_server_env=dict(dev_server_env or {}),
            dev_server_ready_url=dev_server_ready_url,
            dev_server_ready_timeout_sec=dev_server_ready_timeout_sec,
        )

        event_log = self._event_log(requirement_id)
        event_log.append(
            "requirement.e2e_run_started",
            step_key=f"R-E2ERun:{e2e_run_id}",
            payload={
                "stage": "stage3",
                "e2e_run_id": e2e_run_id,
                "purpose": purpose,
                "scope": scope,
                "repo_id": target_repo_id,
                "message": f"已启动 E2E 运行 {e2e_run_id}（{purpose} / {scope}）",
            },
        )

        queued_summary: E2eRunSummary | None = None
        if not sync:
            queued_summary = self.store.create_e2e_run(
                E2eRunSummary(
                    e2e_run_id=e2e_run_id,
                    sequence=1,
                    requirement_id=requirement_id,
                    repo_id=target_repo_id,
                    purpose=purpose,
                    origin="local_run",
                    scope=scope,
                    base_url=config.base_url,
                    status="queued",
                    counts=E2eCounts(),
                    snapshot=snapshot,
                    environment_confirmed=environment_confirmed,
                    execution_complete=False,
                    parent_run_id=parent_run_id,
                    report_dir=str(output_dir),
                    started_at=datetime.now(timezone.utc),
                    finished_at=None,
                )
            )

        async def _execute_with_worktree() -> E2eRunSummary:
            worktree_created = False
            try:
                await asyncio.to_thread(_create_e2e_worktree, repo_path, worktree_path, commit_sha)
                worktree_created = True
                summary = await self.e2e_runner.execute(config)
                event_log.append(
                    "requirement.e2e_run_completed",
                    step_key=f"R-E2ERun:{e2e_run_id}",
                    payload={
                        "stage": "stage3",
                        "e2e_run_id": summary.e2e_run_id,
                        "sequence": summary.sequence,
                        "purpose": summary.purpose,
                        "status": summary.status,
                        "execution_complete": summary.execution_complete,
                        "message": f"E2E 运行 {summary.e2e_run_id}（#{summary.sequence}）结束：{summary.status}",
                    },
                )
                cleanup_e2e_artifacts(self.store, requirement_id)
                return summary
            except asyncio.CancelledError:
                try:
                    cur, _ = self.store.get_e2e_run(requirement_id, e2e_run_id)
                    if cur.status in {"queued", "running"}:
                        self.store.update_e2e_run_state(
                            cur.model_copy(
                                update={
                                    "status": "canceled",
                                    "execution_complete": False,
                                    "finished_at": datetime.now(timezone.utc),
                                }
                            )
                        )
                except Exception:
                    pass
                raise
            except Exception as exc:
                err_msg = redact_secrets(str(exc) or exc.__class__.__name__)
                final_summary: E2eRunSummary | None = None
                try:
                    cur, _ = self.store.get_e2e_run(requirement_id, e2e_run_id)
                    if cur.status in {"queued", "running"}:
                        final_summary = cur.model_copy(
                            update={
                                "status": "error",
                                "execution_complete": False,
                                "error_message": err_msg,
                                "finished_at": datetime.now(timezone.utc),
                            }
                        )
                        self.store.update_e2e_run_state(final_summary)
                    else:
                        final_summary = cur
                except KeyError:
                    now = datetime.now(timezone.utc)
                    final_summary = self.store.create_e2e_run(
                        E2eRunSummary(
                            e2e_run_id=e2e_run_id,
                            sequence=1,
                            requirement_id=requirement_id,
                            repo_id=target_repo_id,
                            purpose=purpose,
                            origin="local_run",
                            scope=scope,
                            base_url=config.base_url,
                            status="error",
                            counts=E2eCounts(),
                            snapshot=snapshot,
                            environment_confirmed=environment_confirmed,
                            execution_complete=False,
                            parent_run_id=parent_run_id,
                            report_dir=str(output_dir),
                            error_message=err_msg,
                            started_at=now,
                            finished_at=now,
                        )
                    )
                event_log.append(
                    "requirement.e2e_run_completed",
                    step_key=f"R-E2ERun:{e2e_run_id}",
                    payload={
                        "stage": "stage3",
                        "e2e_run_id": e2e_run_id,
                        "sequence": final_summary.sequence if final_summary else 1,
                        "purpose": purpose,
                        "status": "error",
                        "execution_complete": False,
                        "message": f"E2E 运行 {e2e_run_id} 异常终止：{err_msg}",
                    },
                )
                cleanup_e2e_artifacts(self.store, requirement_id)
                if sync:
                    raise
                assert final_summary is not None
                return final_summary
            finally:
                if worktree_created or worktree_path.exists():
                    try:
                        await asyncio.shield(
                            asyncio.to_thread(_remove_e2e_worktree, repo_path, worktree_path)
                        )
                    except Exception:
                        pass
                self._e2e_tasks.pop((requirement_id, e2e_run_id), None)

        if sync:
            summary = await _execute_with_worktree()
            return e2e_run_id, summary, self.status(requirement_id)

        task = asyncio.create_task(_execute_with_worktree())
        self._e2e_tasks[(requirement_id, e2e_run_id)] = task
        return e2e_run_id, queued_summary, self.status(requirement_id)

    async def cancel_e2e_run(self, requirement_id: str, e2e_run_id: str) -> RequirementStatus:
        self.store.get(requirement_id)
        summary, _ = self.store.get_e2e_run(requirement_id, e2e_run_id)
        if summary.status not in {"queued", "running"}:
            return self.status(requirement_id)
        canceled = await self.e2e_runner.cancel(requirement_id, e2e_run_id)
        task = self._e2e_tasks.get((requirement_id, e2e_run_id))
        if task is not None and not task.done():
            if not canceled:
                task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except (asyncio.CancelledError, TimeoutError, Exception):
                pass
        self._event_log(requirement_id).append(
            "requirement.e2e_run_canceled",
            step_key=f"R-E2ECancel:{e2e_run_id}",
            payload={
                "stage": "stage3",
                "e2e_run_id": e2e_run_id,
                "message": f"已请求取消 E2E 运行 {e2e_run_id}",
            },
        )
        return self.status(requirement_id)

    async def submit_e2e_failure_feedback(
        self,
        requirement_id: str,
        e2e_run_id: str,
        *,
        note: str = "",
    ) -> RequirementStatus:
        """Convert a failed/errored E2E run into unified project-level feedback & triage (works for 1-repo and N-repo)."""
        self.store.get(requirement_id)
        summary, detail = self.store.get_e2e_run(requirement_id, e2e_run_id)
        if summary.feedback_id:
            return self.status(requirement_id)
        if summary.status in {"queued", "running"}:
            raise ValueError("E2E 运行尚未结束，无法提交失败反馈。")
        if summary.status == "passed":
            raise ValueError("已通过的 E2E 运行无需提交失败反馈。")

        desc_lines = [
            f"E2E 运行 {summary.e2e_run_id}（#{summary.sequence}，{summary.purpose}）未通过，状态：{summary.status}。",
            f"目标仓库：{summary.repo_id or '未指定'}；范围：{summary.scope}；统计：通过 {summary.counts.passed}/{summary.counts.total}，失败 {summary.counts.failed}，异常 {summary.counts.error}。",
        ]
        if summary.error_message:
            desc_lines.append(f"运行错误：{redact_secrets(summary.error_message)}")
        if note.strip():
            desc_lines.append(f"补充说明：{note.strip()}")

        log_lines: list[str] = []
        images: list[tuple[str, bytes]] = []
        report_root = Path(summary.report_dir).resolve() if summary.report_dir else None

        if detail is not None:
            for case in detail.cases:
                if case.status in {"failed", "error", "timed_out"}:
                    desc_lines.append(
                        f"- 失败用例 `{case.case_id}`（{case.name}）：{redact_secrets(case.error_summary or case.status)}"
                    )
                    log_lines.append(f"[{case.case_id}] status={case.status} error={case.error_summary}")
                    for req in case.failed_requests[:5]:
                        log_lines.append(
                            f"  HTTP {req.method} {req.url} -> {req.status} (trace={req.trace_id or '-'})"
                        )
                    if report_root is not None and case.screenshot_path and len(images) < 5:
                        rel_shot = case.screenshot_path.strip().lstrip("/")
                        img_file = (report_root / rel_shot).resolve()
                        if (
                            rel_shot
                            and img_file.is_relative_to(report_root)
                            and img_file.is_file()
                            and img_file.suffix.lower() in IMAGE_MEDIA_TYPES
                        ):
                            images.append((f"{case.case_id}{img_file.suffix.lower()}", img_file.read_bytes()))

        feedback_id = new_id("ifb")
        await self.submit_integration_feedback(
            requirement_id,
            description="\n".join(desc_lines),
            logs=redact_secrets("\n".join(log_lines)),
            images=images,
            allow_single_repo=True,
            feedback_id=feedback_id,
        )
        self.store.link_e2e_run_feedback(requirement_id, e2e_run_id, feedback_id)
        return self.status(requirement_id)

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
