"""E2E local execution, worktree isolation, artifact serving, cancel, and failure feedback."""

from __future__ import annotations

import asyncio
import mimetypes
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from agentforge.e2e.models import (
    E2eCounts,
    E2eRunSummary,
)
from agentforge.e2e.runner import E2eRunConfig, cleanup_e2e_artifacts, redact_secrets
from agentforge.kernel.store import new_id
from agentforge.requirements.models import RequirementStatus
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


class RequirementE2eExecMixin:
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
