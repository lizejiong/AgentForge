"""Preview only registered repositories, then recheck the actual frozen trees on creation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentforge.kernel import remote_git
from agentforge.kernel.git_manager import GitManager
from agentforge.requirements._managed_repos import RepositoryConflict
from agentforge.requirements.models import Candidate, CandidateRequest, Repository

if TYPE_CHECKING:
    from agentforge.requirements.controller import RequirementController


def validate_range(candidate: Candidate, selection: CandidateRequest | None = None) -> None:
    """Also guard direct API creation, revisions, and non-identical commits with the same tree."""
    base, target = candidate.base_commit_sha, candidate.target_commit_sha
    if selection and (
        (selection.expected_base_commit_sha and selection.expected_base_commit_sha != base)
        or (selection.expected_target_commit_sha and selection.expected_target_commit_sha != target)
    ):
        raise RepositoryConflict(f"{candidate.repo_id} 预览后分支已变化，请重新预览并确认。")
    git = GitManager(candidate.path)
    if not target or base == target:
        raise ValueError(f"{candidate.repo_id} 基准和目标相同，请选择有变更的分支。")
    base_tree, target_tree = (git.get_ref_sha(f"{sha}^{{tree}}") for sha in (base, target))
    if not base_tree or not target_tree or base_tree == target_tree:
        raise ValueError(f"{candidate.repo_id} 没有可核验的文件变更，请检查基准和目标。")


def preview_range(
    ctrl: RequirementController, project_id: str, repo: Repository, base_ref: str, target_ref: str,
) -> dict:
    if not base_ref.strip() or not target_ref.strip():
        raise ValueError("请选择对照基准和待验收目标。")
    if repo.source_mode == "managed":
        item = ctrl._managed(project_id, repo.repo_id)
        with ctrl._repo_lock(item):
            ctrl.validate_managed_binding(project_id, repo)
            base = ctrl._fetch_locked(item, remote_git.branch_ref(base_ref))
            target = base if base_ref == target_ref else ctrl._fetch_locked(item, remote_git.branch_ref(target_ref))
            return _diff_stats(repo, base, target)
    base = ctrl._resolve_commit(repo.path, base_ref)
    target = ctrl._resolve_commit(repo.path, target_ref)
    return _diff_stats(repo, base, target)


def _diff_stats(repo: Repository, base: str, target: str) -> dict:
    revision = f"{base}..{target}"
    count = int(remote_git.git(repo.path, "rev-list", "--count", revision, "--"))
    stats = remote_git.git(repo.path, "diff", "--no-ext-diff", "--no-textconv", "--numstat", revision, "--")
    if not stats:
        raise ValueError(f"{repo.repo_id} 没有文件变更，请重新选择基准和目标。")
    lines = [row.split("\t", 2) for row in stats.split("\n")]
    return {
        "base_commit_sha": base, "target_commit_sha": target, "commits": count, "files": len(lines),
        "additions": sum(int(row[0]) for row in lines if row[0].isdigit()),
        "deletions": sum(int(row[1]) for row in lines if row[1].isdigit()),
    }
