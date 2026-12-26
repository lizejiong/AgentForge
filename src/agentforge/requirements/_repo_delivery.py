"""Per-repository reverification, branch merge, and PR creation."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Literal

from agentforge.kernel import remote_git
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.store import utc_now_iso
from agentforge.requirements._vcs import provider_for, verified_report_head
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

        def _bump_e2e_revision(row: RequirementRecord) -> None:
            row.e2e_snapshot_revision += 1
            row.external_test_baseline = {}
            row.external_drift = []

        self.store.update(requirement_id, _bump_e2e_revision)
        return self.status(requirement_id)

    def _ready_delivery_target(
        self, requirement_id: str, repo_id: str, target_branch: str | None = None
    ) -> tuple[RequirementRecord, Path, str, str, str]:
        record = self.store.get(requirement_id)
        if not record.approved_at or record.plan is None:
            raise ValueError("请先批准规格并完成仓内验收后再交付。")
        if repo_id not in record.run_ids:
            raise KeyError(f"Repository {repo_id} does not have a dispatched Run in {requirement_id}.")
        repo = self._frozen_repositories(record)[repo_id]
        ctrl = self._controller(repo)
        snap = ctrl.get_status(record.run_ids[repo_id])
        if snap.status != "COMPLETED" or snap.report_valid is not True:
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
        record = self.store.get(requirement_id)
        repo = self._frozen_repositories(record)[repo_id]
        if repo.source_mode == "managed":
            raise ValueError("Managed repositories must be delivered through a remote PR")
        with remote_git.repository_lock(self._delivery_lock_path(repo)):
            return self._merge_repository_locked(requirement_id, repo_id, strategy, target_branch)

    @staticmethod
    def _qualified_head(repo_path, snap, source_branch, verified_sha):
        """Pin the checked archive commit, including any report-only commits after verification."""
        git = GitManager(repo_path)
        head = git.get_ref_sha(f"refs/heads/{source_branch}")
        if (not head or not verified_sha or snap.status != "COMPLETED" or snap.lock.locked
                or snap.report_valid is not True or snap.integration_branch != source_branch
                or snap.verified_commit_sha != verified_sha
                or git.get_head_sha(git.integration_dir(snap.run_slug)) != head
                or not verified_report_head(repo_path, snap.run_slug, verified_sha, head)):
            raise ValueError("交付分支与验收记录不一致或仍在运行，请核对后重新验收。")
        return head

    def _merge_repository_locked(self, requirement_id, repo_id, strategy, target_branch):
        record, repo_path, source_branch, target, verified_sha = self._ready_delivery_target(
            requirement_id, repo_id, target_branch
        )
        if repo_id in record.pending_deliveries:
            raise ValueError("RECONCILE_REQUIRED: resolve the pending remote PR before local merge")

        repo = self._frozen_repositories(record)[repo_id]
        snap = self._controller(repo).get_status(record.run_ids[repo_id])
        head = self._qualified_head(repo_path, snap, source_branch, verified_sha)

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
            merged = _git("merge", "--squash", head)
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
                head,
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
            head_commit_sha=head,
            delivered_at=utc_now_iso(),
        )

        def _save(row: RequirementRecord) -> None:
            row.deliveries = {**row.deliveries, repo_id: delivery}
            row.pending_deliveries.pop(repo_id, None)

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
        record = self.store.get(requirement_id)
        repo = self._frozen_repositories(record)[repo_id]
        with remote_git.repository_lock(self._delivery_lock_path(repo)):
            return self._create_repository_pr_locked(requirement_id, repo_id, title, base_branch, draft)

    def _delivery_lock_path(self, repo) -> Path:
        if repo.source_mode == "managed":
            name = repo.managed_repo_id + ".lock"
        else:
            identity = hashlib.sha256(os.path.normcase(str(repo.path.resolve())).encode()).hexdigest()
            name = f"delivery-{identity}.lock"
        return self.store.root / "managed_locks" / name

    def _create_repository_pr_locked(self, requirement_id, repo_id, title, base_branch, draft):
        record, repo_path, source_branch, target, verified_sha = self._ready_delivery_target(
            requirement_id, repo_id, base_branch
        )
        repo = self._frozen_repositories(record)[repo_id]
        managed = repo.source_mode == "managed"
        ctrl = self._controller(repo)
        snap = ctrl.get_status(record.run_ids[repo_id])
        head = GitManager(repo_path).get_ref_sha(f"refs/heads/{source_branch}")
        if not verified_sha or snap.report_valid is not True or not head or snap.status != "COMPLETED" or snap.lock.locked:
            raise ValueError("Delivery requires a valid verified commit and integration branch")
        if managed:
            item = self._managed(record.project_id, repo_id)
            if (item.managed_repo_id != repo.managed_repo_id or item.remote != repo.remote
                    or self._managed_path(item) != repo_path or item.status != "ready"):
                raise ValueError("Managed repository identity changed")
            remote = remote_git.canonical_remote(repo.remote or "")
        else:
            remote = remote_git.canonical_remote(remote_git.git(repo_path, "config", "--local", "--get-all", "remote.origin.url"), require_allowed=False)
        remote_git.validate_checkout(repo_path, remote, require_allowed=managed)
        provider = provider_for(remote)
        remote_git.branch_ref(source_branch)
        remote_git.branch_ref(target)
        frozen_base = next(c.base_ref for c in record.candidates if c.repo_id == repo_id)
        if source_branch in {target, frozen_base, snap.orig_branch}:
            raise ValueError("Cannot push the delivery to the target branch")
        if self._qualified_head(repo_path, snap, source_branch, verified_sha) != head:
            raise ValueError("Delivery changed during qualification")
        pending = RepositoryDelivery(mode="pr", target_branch=target, source_branch=source_branch,
                                     commit_sha=verified_sha, head_commit_sha=head, remote=remote,
                                     provider="github", draft=draft, delivered_at=utc_now_iso(), state="reconcile_required")
        intent_fields = ("target_branch", "source_branch", "commit_sha", "head_commit_sha", "remote", "provider", "draft")
        previous = record.pending_deliveries.get(repo_id)
        if previous is not None and any(getattr(previous, key) != getattr(pending, key) for key in intent_fields):
            raise ValueError("RECONCILE_REQUIRED: previous pending delivery has a different identity; resolve it first")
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
        pr_title = redact_text((title or record.title).strip())[:250]
        pr_body = redact_text("\n".join(body_lines))[:12000] + "\n"

        marker = f"<!-- agentforge:{requirement_id}:{repo_id}:{verified_sha} -->"
        pr_body += "\n" + marker
        identity = dict(source=source_branch, target=target, head=head, draft=draft, marker=marker)
        self.store.update(requirement_id, lambda row: row.pending_deliveries.update({repo_id: pending}))
        # Reconcile an existing PR before pushing. In particular, a merged PR's
        # branch may already have been deleted and must not be recreated.
        receipt = provider.find_pr(repo_path, **identity)
        if receipt is None:
            actual = remote_git.remote_head(repo_path, remote, source_branch, managed=managed)
            if actual is not None and actual != head:
                raise ValueError("STALE_HEAD: remote delivery branch differs from the verified delivery intent")
            if actual is None:
                # Push the exact qualified object, never a mutable branch ref.
                # Re-check acceptance and ensure no branch movement after qualification.
                latest = ctrl.get_status(record.run_ids[repo_id])
                if (latest.status != "COMPLETED" or latest.lock.locked or latest.report_valid is not True
                        or latest.verified_commit_sha != verified_sha or latest.integration_branch != source_branch
                        or GitManager(repo_path).get_ref_sha(f"refs/heads/{source_branch}") != head):
                    raise ValueError("Delivery changed before push")
                try:
                    remote_git.push(repo_path, remote, head, source_branch, target, managed=managed)
                except (OSError, ValueError):
                    if remote_git.remote_head(repo_path, remote, source_branch, managed=managed) != head:
                        raise ValueError("RECONCILE_REQUIRED: remote push result is uncertain; retry to reconcile") from None
                if remote_git.remote_head(repo_path, remote, source_branch, managed=managed) != head:
                    raise ValueError("RECONCILE_REQUIRED: remote head could not be confirmed")
            receipt = provider.create_or_find_pr(repo_path, title=pr_title, body=pr_body, **identity)
        pr_url, pr_number = receipt.url, receipt.number
        delivery = pending.model_copy(update={"pr_url": pr_url, "pr_number": pr_number, "state": receipt.state})
        def _save(row: RequirementRecord) -> None:
            row.deliveries = {**row.deliveries, repo_id: delivery}
            row.pending_deliveries.pop(repo_id, None)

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
