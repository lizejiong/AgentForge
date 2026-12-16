"""Per-repository reverification, branch merge, and PR creation."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Literal

from agentforge.kernel.store import utc_now_iso
from agentforge.requirements.models import (
    RepositoryDelivery,
    RequirementRecord,
    RequirementStatus,
)


class RequirementRepoDeliveryMixin:
    async def reverify_repository(
        self, requirement_id: str, repo_id: str, *, background: bool = True
    ) -> RequirementStatus:
        record = self.store.get(requirement_id)
        if not record.approved_at or record.plan is None:
            raise ValueError("Approve the delivery plan before reverifying a repository.")
        if repo_id not in record.run_ids:
            raise KeyError(f"Repository {repo_id} does not have a dispatched Run in {requirement_id}.")
        ctrl = self._controller(self._frozen_repositories(record)[repo_id])
        res = await ctrl.reverify_run(record.run_ids[repo_id], background=background)
        if not res.ok:
            raise ValueError(res.message)
        return self.status(requirement_id)

    def _ready_delivery_target(
        self, requirement_id: str, repo_id: str, target_branch: str | None = None
    ) -> tuple[RequirementRecord, Path, str, str, str]:
        record = self.store.get(requirement_id)
        if not record.approved_at or record.plan is None:
            raise ValueError("请先批准规格并完成仓内验收后再交付。")
        req_status = self.status(requirement_id)
        if req_status.e2e_acceptance.enabled and req_status.e2e_acceptance.status not in {
            "passed",
            "waived",
        }:
            raise ValueError(
                f"需求 {requirement_id} 的 E2E 验收门禁尚未通过（当前状态：{req_status.e2e_acceptance.status}），暂不可交付。"
            )
        if repo_id not in record.run_ids:
            raise KeyError(f"Repository {repo_id} does not have a dispatched Run in {requirement_id}.")
        repo = self._frozen_repositories(record)[repo_id]
        ctrl = self._controller(repo)
        snap = ctrl.get_status(record.run_ids[repo_id])
        if snap.status != "COMPLETED" or snap.report_valid is False:
            raise ValueError(f"仓库 {repo_id} 尚未完成有效验收（当前状态：{snap.status}），暂不可交付。")
        source_branch = snap.integration_branch
        if not source_branch:
            raise ValueError(f"仓库 {repo_id} 缺少交付分支信息。")
        cand = next((c for c in record.candidates if c.repo_id == repo_id), None)
        resolved_target = (target_branch or (cand.base_ref if cand else "") or "").strip()
        if not resolved_target or resolved_target == "HEAD":
            branch_proc = subprocess.run(
                ["git", "-C", str(repo.path), "symbolic-ref", "--short", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            resolved_target = branch_proc.stdout.strip() or "main"
        return record, repo.path, source_branch, resolved_target, (snap.verified_commit_sha or "")

    def merge_repository(
        self,
        requirement_id: str,
        repo_id: str,
        *,
        strategy: Literal["merge", "squash"] = "merge",
        target_branch: str | None = None,
    ) -> RequirementStatus:
        """Safely merge or squash-merge a verified repository delivery branch into its local target branch."""
        record, repo_path, source_branch, target, _ = self._ready_delivery_target(
            requirement_id, repo_id, target_branch
        )

        def _git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", "-C", str(repo_path), *args],
                capture_output=True,
                text=True,
                check=False,
            )

        author_flags: list[str] = []
        if not _git("config", "--get", "user.name").stdout.strip():
            author_flags.extend(["-c", "user.name=AgentForge"])
        if not _git("config", "--get", "user.email").stdout.strip():
            author_flags.extend(["-c", "user.email=agentforge@localhost"])

        status_proc = _git("status", "--porcelain")
        if status_proc.returncode != 0:
            raise ValueError(f"无法检查仓库 {repo_id} 状态：{status_proc.stderr.strip()}")
        if status_proc.stdout.strip():
            raise ValueError(
                f"目标仓库 {repo_id} 存在未提交改动，请先提交或暂存后再一键合入。"
            )

        verify_target = _git("rev-parse", "--verify", f"refs/heads/{target}")
        if verify_target.returncode != 0:
            raise ValueError(f"目标分支 `{target}` 不存在，请确认分支名称。")

        checkout = _git("checkout", target)
        if checkout.returncode != 0:
            raise ValueError(f"切换到目标分支 `{target}` 失败：{checkout.stderr.strip()}")

        commit_title = f"feat({repo_id}): {record.title}"
        if strategy == "squash":
            merged = _git("merge", "--squash", source_branch)
            if merged.returncode != 0:
                _git("reset", "--merge")
                raise ValueError(
                    "压缩合入存在代码冲突，已自动回滚工作区，请展开下方手动命令在本地解决冲突。"
                )
            committed = _git(
                *author_flags,
                "commit",
                "-m",
                commit_title,
                "-m",
                f"AgentForge-Requirement: {record.requirement_id}\nAgentForge-Source-Branch: {source_branch}",
            )
            if committed.returncode != 0:
                detail = (committed.stderr or committed.stdout).strip()
                if "nothing to commit" not in detail.lower():
                    raise ValueError(f"提交压缩合入失败：{detail}")
        else:
            merged = _git(
                *author_flags,
                "merge",
                "--no-ff",
                source_branch,
                "-m",
                f"Merge {source_branch} into {target}: {record.title}",
            )
            if merged.returncode != 0:
                _git("merge", "--abort")
                raise ValueError(
                    "合入存在代码冲突，已自动回滚工作区，请展开下方手动命令在本地解决冲突。"
                )

        head_sha = _git("rev-parse", "HEAD").stdout.strip()
        delivery = RepositoryDelivery(
            mode=strategy,
            target_branch=target,
            source_branch=source_branch,
            commit_sha=head_sha,
            delivered_at=utc_now_iso(),
        )

        def _save(row: RequirementRecord) -> None:
            row.deliveries = {**row.deliveries, repo_id: delivery}

        self.store.update(requirement_id, _save)
        self._event_log(requirement_id).append(
            "requirement.repo_delivered",
            step_key=f"R-Deliver:{repo_id}",
            payload={
                "stage": "stage3",
                "repo_id": repo_id,
                "mode": strategy,
                "target_branch": target,
                "commit_sha": head_sha,
                "message": f"{repo_id} 已通过 {strategy} 合入 `{target}` ({head_sha[:8]})",
            },
        )
        return self.status(requirement_id)

    def create_repository_pr(
        self,
        requirement_id: str,
        repo_id: str,
        *,
        title: str | None = None,
        base_branch: str | None = None,
        draft: bool = False,
    ) -> RequirementStatus:
        """Push the verified delivery branch to origin and create a GitHub PR with structured acceptance summary."""
        import re as _re
        import shutil as _shutil

        record, repo_path, source_branch, target, verified_sha = self._ready_delivery_target(
            requirement_id, repo_id, base_branch
        )
        if not _shutil.which("gh"):
            raise ValueError("当前环境未安装 GitHub CLI (`gh`)，请展开下方手动命令操作。")

        remote_proc = subprocess.run(
            ["git", "-C", str(repo_path), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=False,
        )
        if remote_proc.returncode != 0 or not remote_proc.stdout.strip():
            raise ValueError(f"仓库 {repo_id} 未配置远端 `origin`，无法推送分支创建 PR。")

        push_proc = subprocess.run(
            ["git", "-C", str(repo_path), "push", "-u", "origin", source_branch],
            capture_output=True,
            text=True,
            check=False,
        )
        if push_proc.returncode != 0:
            raise ValueError(f"推送分支 `{source_branch}` 失败：{(push_proc.stderr or push_proc.stdout).strip()}")

        overview = self.acceptance_overview(requirement_id)
        repo_ov = next((r for r in overview.get("repositories", []) if r.get("repo_id") == repo_id), None)
        body_lines = [
            f"## 需求概述：{record.title}",
            "",
            f"- **需求 ID**：`{record.requirement_id}` (v{record.version})",
            f"- **仓库**：`{repo_id}`",
            f"- **受验提交**：`{verified_sha[:12] or source_branch}`",
        ]
        if record.plan and record.plan.goal:
            body_lines.extend(["", "### 交付目标", "", record.plan.goal])
        if repo_ov and repo_ov.get("verdicts"):
            body_lines.extend(["", "### 仓内验收核验清单", ""])
            for v in repo_ov["verdicts"]:
                mark = "x" if v.get("status") == "Verified" else " "
                rationale = f" — {v['rationale']}" if v.get("rationale") else ""
                body_lines.append(f"- [{mark}] **{v.get('ac_id')}** (`{v.get('status')}`){rationale}")
        if repo_ov and repo_ov.get("test_summary"):
            ts = repo_ov["test_summary"]
            body_lines.extend(
                [
                    "",
                    f"### 自动化测试：{ts['passed']}/{ts['total']} 通过（通过率 {ts['pass_rate']}%）",
                ]
            )
        pr_title = (title or record.title).strip()
        pr_body = "\n".join(body_lines) + "\n"

        cmd = [
            "gh",
            "pr",
            "create",
            "--base",
            target,
            "--head",
            source_branch,
            "--title",
            pr_title,
            "--body",
            pr_body,
        ]
        if draft:
            cmd.append("--draft")
        pr_proc = subprocess.run(cmd, cwd=str(repo_path), capture_output=True, text=True, check=False)
        output_text = (pr_proc.stdout + "\n" + pr_proc.stderr).strip()
        url_match = _re.search(r"https?://\S+/pull/(\d+)", output_text)
        if pr_proc.returncode != 0 and not url_match:
            raise ValueError(f"创建 PR 失败：{output_text}")

        pr_url = url_match.group(0) if url_match else ""
        pr_number = int(url_match.group(1)) if url_match else None
        delivery = RepositoryDelivery(
            mode="pr",
            target_branch=target,
            source_branch=source_branch,
            commit_sha=verified_sha,
            pr_url=pr_url,
            pr_number=pr_number,
            draft=draft,
            delivered_at=utc_now_iso(),
        )

        def _save(row: RequirementRecord) -> None:
            row.deliveries = {**row.deliveries, repo_id: delivery}

        self.store.update(requirement_id, _save)
        self._event_log(requirement_id).append(
            "requirement.repo_delivered",
            step_key=f"R-Deliver:{repo_id}",
            payload={
                "stage": "stage3",
                "repo_id": repo_id,
                "mode": "pr",
                "target_branch": target,
                "pr_url": pr_url,
                "pr_number": pr_number,
                "message": f"{repo_id} 已创建 PR #{pr_number or ''} → `{target}`",
            },
        )
        return self.status(requirement_id)
