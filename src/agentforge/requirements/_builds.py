"""Resolve the build inputs of a single revision without moving the common checkout."""
from __future__ import annotations

import os
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

import yaml

from agentforge.config.build_profile import BuildProfile, FrozenBuild
from agentforge.config.loader import inspect_repo_commands, load_config
from agentforge.config.schema import ProjectCommandsConfig
from agentforge.config.toolchains import resolve_tools
from agentforge.kernel import remote_git
from agentforge.kernel.git_manager import GitManager
from agentforge.requirements.models import Candidate, Repository

# Read only fixed, regular files. Never extract a repository-supplied symlink or run its hooks.
_CONTENT = {".agentforge/config.yaml", "package.json", "pyproject.toml"}
_MARKERS = {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "setup.py", "requirements.txt", "pytest.ini",
            "pom.xml", "build.gradle", "build.gradle.kts", "gradlew", "mvnw", "go.mod"}


@lru_cache(maxsize=128)
def _inputs(root: Path, sha: str) -> dict[str, bytes]:
    def git(*args: str) -> bytes:
        result = subprocess.run(["git", "--no-replace-objects", "-C", str(root), *args],
                                env=remote_git._environment(), timeout=15, capture_output=True)
        if result.returncode:
            raise ValueError("无法读取托管仓库的构建配置，请重新同步")
        return result.stdout

    files = {}
    for row in git("ls-tree", "-lz", sha, "--", *sorted(_CONTENT | _MARKERS)).split(b"\0"):
        if not row:
            continue
        entry, raw_path = row.split(b"\t", 1)
        mode, _, oid, size = entry.split()
        name = os.fsdecode(raw_path)
        if name not in _CONTENT | _MARKERS or mode not in (b"100644", b"100755"):
            continue
        if name in _CONTENT and int(size) > 1024 * 1024:
            raise ValueError(f"构建配置文件过大：{name}")
        files[name] = git("cat-file", "blob", oid.decode()) if name in _CONTENT else b""
    return files


def latest_revision(repo: Repository) -> str:
    ref = f"refs/remotes/origin/{repo.base_ref}" if repo.source_mode == "managed" else repo.base_ref
    sha = GitManager(repo.path).get_ref_sha(f"{ref}^{{commit}}")
    if not sha:
        raise ValueError("默认分支未同步，请重新 Fetch")
    return sha


def _read_project(root: Path) -> ProjectCommandsConfig:
    try:
        return load_config(root).project
    except (yaml.YAMLError, ValueError) as exc:
        raise ValueError("无法读取项目配置，请检查 .agentforge/config.yaml 与组织配置") from exc


def project_commands(repo: Repository, sha: str) -> ProjectCommandsConfig:
    if repo.source_mode == "managed":
        with tempfile.TemporaryDirectory(prefix="af-build-") as tmp:
            root = Path(tmp)
            for name, content in _inputs(repo.path, sha).items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            project = _read_project(root)
    else:
        project = _read_project(repo.path)
    return repo.build_profile.apply(project) if repo.build_profile else project


def check_test_script(repo_id: str, project: ProjectCommandsConfig) -> None:
    if warning := project.test_report.script_warning(project.test):
        raise ValueError(f"{repo_id} · {warning}")


def freeze_builds(repos: dict[str, Repository], candidates: list[Candidate]) -> dict[str, FrozenBuild]:
    frozen = {}
    for candidate in candidates:
        repo = repos[candidate.repo_id]
        if repo.path != candidate.path or repo.managed_repo_id != candidate.managed_repo_id:
            raise ValueError("仓库绑定已变化，请重新建档")
        sha = candidate.target_commit_sha or candidate.base_commit_sha
        use_local_config = repo.source_mode == "local" and repo.build_profile is None
        if use_local_config and candidate.role != "write":
            continue
        project = project_commands(repo, sha)
        if candidate.role == "write":
            check_test_script(repo.repo_id, project)
        if use_local_config:
            continue
        tools = repo.build_profile.tools if repo.build_profile else {}
        frozen[repo.repo_id] = FrozenBuild(commit=sha, tools=tools, versions=resolve_tools(tools),
                                           project=project, manual=repo.build_profile is not None)
    return frozen


def repo_readiness(repo: Repository) -> dict:
    if repo.source_mode == "local" and repo.build_profile is None:
        return inspect_repo_commands(repo.path)
    try:
        sha = latest_revision(repo)
        cfg = project_commands(repo, sha)
        warning = cfg.test_report.script_warning(cfg.test) if cfg.test else "未配置测试命令，请打开「构建环境」设置。"
        return {"ready": warning is None, "test": cfg.test, "build": cfg.build, "lint": cfg.lint,
                "self_check": cfg.effective_self_check(), "profile": "手动配置" if repo.build_profile else cfg.profile,
                "commit": sha, "warning": warning}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return {"ready": False, "warning": "读取构建配置失败，请检查仓库配置和同步状态。"}


def suggested_profile(repo: Repository, sha: str) -> BuildProfile:
    cfg = project_commands(repo, sha)
    return BuildProfile(install=cfg.worktree_bootstrap.commands, build=cfg.build, lint=cfg.lint,
                        self_check=cfg.self_check, test=cfg.test, test_report=cfg.test_report)
