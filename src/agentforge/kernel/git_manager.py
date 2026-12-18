"""Git integration branch, worktree lifecycle, dependency bootstrap, squash merge, and 2-layer read-only verification."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from agentforge.config.schema import WorktreeBootstrapConfig
from agentforge.kernel.filesystem import remove_tree
from agentforge.kernel.lock import find_processes_using_dir


class GitError(RuntimeError):
    """Raised when a git command fails unexpectedly."""


class MergeConflictError(GitError):
    """Raised when a squash merge hits conflicts on the integration branch."""

    def __init__(self, message: str, conflicted_files: list[str] | None = None) -> None:
        super().__init__(message)
        self.conflicted_files = conflicted_files or []


@dataclass
class MainRepoSnapshot:
    orig_branch: str
    orig_branch_sha: str | None
    porcelain: str
    dirty_file_stats: dict[str, tuple[int, int]] = field(default_factory=dict)


@dataclass
class ReadOnlyCheckResult:
    temp_worktree_clean: bool
    temp_head_unchanged: bool
    integration_head_unchanged: bool
    main_repo_changed: bool
    main_repo_changes: list[str] = field(default_factory=list)
    orig_branch_changed: bool = False
    temp_dirty_files: list[str] = field(default_factory=list)

    @property
    def layer1_ok(self) -> bool:
        return self.temp_worktree_clean and self.temp_head_unchanged and self.integration_head_unchanged

    @property
    def layer2_ok(self) -> bool:
        return not self.main_repo_changed and not self.orig_branch_changed


@dataclass
class CommitInfo:
    sha: str
    subject: str
    body: str
    trailers: dict[str, str]

    @property
    def is_agentforge_commit(self) -> bool:
        return any(k.startswith("AgentForge-") for k in self.trailers)


def make_run_slug(hint: str) -> str:
    """Build <YYYYMMDD>-<short-slug>-<4hex>."""
    date_part = datetime.now(timezone.utc).strftime("%Y%m%d")
    slug = re.sub(r"[^a-z0-9]+", "-", hint.lower()).strip("-")[:24] or "run"
    rand_hex = hashlib.sha256(f"{hint}-{os.urandom(8).hex()}".encode()).hexdigest()[:4]
    return f"{date_part}-{slug}-{rand_hex}"


class GitManager:
    """Deterministic Git operations built strictly on system `git` CLI."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root.resolve()

    def _linked_worktree_git_dir(self, workdir: Path) -> Path | None:
        """Return the worktree-specific git dir if workdir is a linked worktree (never the main repo)."""
        try:
            resolved = workdir.resolve()
        except OSError:
            return None
        if resolved == self.repo_root:
            return None
        dot_git = resolved / ".git"
        if not dot_git.is_file():
            return None
        try:
            first_line = dot_git.read_text(encoding="utf-8").splitlines()[0].strip()
        except (OSError, IndexError):
            return None
        if not first_line.startswith("gitdir:"):
            return None
        raw_dir = first_line.split(":", 1)[1].strip()
        p = Path(raw_dir)
        return p if p.is_absolute() else (resolved / p).resolve()

    def _run_git(
        self,
        args: list[str],
        cwd: Path | None = None,
        check: bool = True,
        env_extra: dict[str, str] | None = None,
        use_bootstrap_exclude: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
        env.setdefault("GIT_AUTHOR_NAME", "AgentForge")
        env.setdefault("GIT_AUTHOR_EMAIL", "agentforge@local")
        env.setdefault("GIT_COMMITTER_NAME", "AgentForge")
        env.setdefault("GIT_COMMITTER_EMAIL", "agentforge@local")
        if env_extra:
            env.update(env_extra)
        effective_cwd = cwd or self.repo_root
        cmd = ["git"]
        if use_bootstrap_exclude and args and args[0] != "worktree":
            wt_git_dir = self._linked_worktree_git_dir(effective_cwd)
            if wt_git_dir is not None:
                excl = wt_git_dir / "af-bootstrap-exclude"
                if excl.is_file() and excl.stat().st_size > 0:
                    cmd.extend(["-c", f"core.excludesFile={excl}"])
        cmd.extend(args)
        res = subprocess.run(
            cmd,
            cwd=str(effective_cwd),
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        if check and res.returncode != 0:
            raise GitError(f"git {' '.join(args)} failed (code {res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
        return res

    # -- Repository & Branch Inspection --
    def ensure_valid_non_empty_repo(self) -> tuple[str, str]:
        """Validate repo has at least one commit; return (orig_branch, head_sha)."""
        res = self._run_git(["rev-parse", "--is-inside-work-tree"], check=False)
        if res.returncode != 0 or res.stdout.strip() != "true":
            raise GitError(f"Not a git repository: {self.repo_root}")

        head_res = self._run_git(["rev-parse", "--verify", "HEAD"], check=False)
        if head_res.returncode != 0:
            raise GitError(
                "Repository is empty (no commits). AgentForge is brownfield-first; "
                "please initialize a scaffold and create an initial commit first."
            )
        head_sha = head_res.stdout.strip()
        branch_res = self._run_git(["symbolic-ref", "--short", "HEAD"], check=False)
        orig_branch = branch_res.stdout.strip() if branch_res.returncode == 0 else f"detached:{head_sha[:8]}"
        return orig_branch, head_sha

    def get_head_sha(self, workdir: Path) -> str:
        return self._run_git(["rev-parse", "HEAD"], cwd=workdir).stdout.strip()

    def get_ref_sha(self, ref: str, workdir: Path | None = None) -> str | None:
        res = self._run_git(["rev-parse", "--verify", ref], cwd=workdir, check=False)
        return res.stdout.strip() if res.returncode == 0 else None

    def get_merge_base(self, ref_a: str, ref_b: str = "HEAD") -> str:
        return self._run_git(["merge-base", ref_a, ref_b]).stdout.strip()

    def detect_default_base_ref(self, target_ref: str = "HEAD") -> str:
        """Compute merge-base against main/master if available, else HEAD~1 or HEAD."""
        for candidate in ("main", "master", "origin/main", "origin/master"):
            sha = self.get_ref_sha(candidate)
            if sha:
                try:
                    mb = self.get_merge_base(candidate, target_ref)
                    if mb and mb != self.get_ref_sha(target_ref):
                        return mb
                except GitError:
                    pass
        parent = self.get_ref_sha(f"{target_ref}~1")
        if parent:
            return parent
        return self.get_ref_sha(target_ref) or self.get_head_sha(self.repo_root)

    def status_porcelain(self, workdir: Path) -> str:
        return self._run_git(["status", "--porcelain=v1", "-uall"], cwd=workdir).stdout

    def is_clean(self, workdir: Path) -> bool:
        return self.status_porcelain(workdir).strip() == ""

    def is_ancestor(self, ancestor_sha: str, descendant_ref: str, workdir: Path) -> bool:
        res = self._run_git(
            ["merge-base", "--is-ancestor", ancestor_sha, descendant_ref],
            cwd=workdir,
            check=False,
        )
        return res.returncode == 0

    def changed_files(
        self, base_sha: str, head_ref: str, workdir: Path, *, pathspecs: tuple[str, ...] = ()
    ) -> list[str]:
        out = self._run_git(
            ["diff", "--name-only", f"{base_sha}..{head_ref}", "--", *pathspecs], cwd=workdir
        ).stdout
        return [line.strip() for line in out.splitlines() if line.strip()]

    def unified_diff(
        self,
        base_sha: str,
        head_ref: str,
        workdir: Path,
        context: int = 3,
        *,
        pathspecs: tuple[str, ...] = (),
    ) -> str:
        return self._run_git(
            ["diff", "-M", f"-U{context}", f"{base_sha}..{head_ref}", "--", *pathspecs], cwd=workdir
        ).stdout

    # -- Worktree Paths --
    def worktrees_base(self, run_slug: str) -> Path:
        return self.repo_root / ".agentforge" / "worktrees" / run_slug

    def integration_dir(self, run_slug: str) -> Path:
        return self.worktrees_base(run_slug) / "integration"

    def task_worktree_dir(self, run_slug: str, task_id: str) -> Path:
        return self.worktrees_base(run_slug) / f"task-{task_id}"

    def task_branch_name(self, run_slug: str, task_id: str) -> str:
        return f"af-tmp/{run_slug}/{task_id}"

    def integration_branch_name(self, run_slug: str) -> str:
        return f"af/{run_slug}"

    # -- Integration Branch & Worktrees --
    def create_integration_worktree(
        self,
        run_slug: str,
        base_commit_sha: str,
        bootstrap: WorktreeBootstrapConfig | None = None,
    ) -> tuple[str, Path]:
        """Create integration branch af/<run-slug> at base_commit_sha and check out to integration worktree."""
        branch = self.integration_branch_name(run_slug)
        wt_dir = self.integration_dir(run_slug)
        wt_dir.parent.mkdir(parents=True, exist_ok=True)
        if not wt_dir.exists():
            if self.get_ref_sha(f"refs/heads/{branch}"):
                self._run_git(["worktree", "add", str(wt_dir), branch])
            else:
                self._run_git(["worktree", "add", "-b", branch, str(wt_dir), base_commit_sha])

        if bootstrap is not None:
            self.ensure_worktree_bootstrap(wt_dir, bootstrap)
        return branch, wt_dir

    def create_task_worktree(
        self,
        run_slug: str,
        task_id: str,
        from_sha: str,
        bootstrap: WorktreeBootstrapConfig | None = None,
    ) -> tuple[str, Path]:
        """Create a read-write task worktree from the latest integration HEAD and run dependency bootstrap."""
        branch = self.task_branch_name(run_slug, task_id)
        wt_dir = self.task_worktree_dir(run_slug, task_id)
        wt_dir.parent.mkdir(parents=True, exist_ok=True)

        if wt_dir.exists():
            self.remove_worktree(wt_dir, branch=branch)

        if self.get_ref_sha(f"refs/heads/{branch}"):
            self._run_git(["branch", "-D", branch], check=False)

        self._run_git(["worktree", "add", "-b", branch, str(wt_dir), from_sha])

        if bootstrap is not None:
            self.ensure_worktree_bootstrap(wt_dir, bootstrap)
        return branch, wt_dir

    @staticmethod
    def _norm_bootstrap_rel(rel: str) -> str:
        p = rel.strip()
        while p.startswith("./"):
            p = p[2:]
        return p.lstrip("/").rstrip("/")

    def ensure_worktree_bootstrap(
        self,
        wt_dir: Path,
        bootstrap: WorktreeBootstrapConfig | None,
    ) -> None:
        """Idempotently prepare dependencies for a read-write worktree (NEVER for read-only temp worktrees)."""
        if bootstrap is None or not wt_dir.exists():
            return
        self._bootstrap_worktree(wt_dir, bootstrap)

    def _record_worktree_bootstrap_metadata(
        self,
        wt_dir: Path,
        managed_paths: list[str],
        symlink_paths: list[str],
    ) -> None:
        """Record worktree-local git excludes and symlink list inside this worktree's git dir only."""
        wt_git_dir = self._linked_worktree_git_dir(wt_dir)
        if wt_git_dir is None:
            return

        if symlink_paths:
            sym_file = wt_git_dir / "af-bootstrap-symlinks"
            existing_syms = set(sym_file.read_text(encoding="utf-8").splitlines()) if sym_file.is_file() else set()
            merged_syms = sorted(s for s in (existing_syms | set(symlink_paths)) if s)
            sym_file.write_text("\n".join(merged_syms) + "\n", encoding="utf-8")

        if not managed_paths:
            return

        exclude_entries: list[str] = []
        for rel in managed_paths:
            ls_res = self._run_git(
                ["ls-files", "--error-unmatch", "--", rel],
                cwd=wt_dir,
                check=False,
                use_bootstrap_exclude=False,
            )
            if ls_res.returncode == 0:
                # Never exclude tracked files from git status
                continue
            ign_res = self._run_git(
                ["check-ignore", "-q", "--", rel],
                cwd=wt_dir,
                check=False,
                use_bootstrap_exclude=False,
            )
            if ign_res.returncode != 0:
                exclude_entries.append(f"/{rel}")

        if not exclude_entries:
            return

        excl_file = wt_git_dir / "af-bootstrap-exclude"
        existing_lines: list[str] = []
        if excl_file.is_file():
            existing_lines = excl_file.read_text(encoding="utf-8").splitlines()
        else:
            # Preserve any user-level core.excludesFile entries if configured
            cfg_res = self._run_git(
                ["config", "--path", "--get", "core.excludesFile"],
                cwd=wt_dir,
                check=False,
                use_bootstrap_exclude=False,
            )
            if cfg_res.returncode == 0:
                global_excl = Path(cfg_res.stdout.strip())
                if global_excl.is_file():
                    try:
                        existing_lines = global_excl.read_text(encoding="utf-8").splitlines()
                    except OSError:
                        existing_lines = []

        seen = set(existing_lines)
        for entry in exclude_entries:
            if entry not in seen:
                existing_lines.append(entry)
                seen.add(entry)
        excl_file.write_text("\n".join(existing_lines) + "\n", encoding="utf-8")

    def _bootstrap_worktree(self, wt_dir: Path, bootstrap: WorktreeBootstrapConfig) -> None:
        """Apply dependency symlinks, copies, env files, and optional commands (read-write worktrees ONLY)."""
        managed_paths: list[str] = []
        symlink_paths: list[str] = []

        for rel in bootstrap.symlinks:
            norm = self._norm_bootstrap_rel(rel)
            if not norm:
                continue
            src = (self.repo_root / norm).resolve()
            dst = wt_dir / norm
            if src.exists():
                if not dst.exists() and not dst.is_symlink():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(src, dst)
                if dst.is_symlink():
                    managed_paths.append(norm)
                    symlink_paths.append(norm)

        for rel in bootstrap.copies:
            norm = self._norm_bootstrap_rel(rel)
            if not norm:
                continue
            src = self.repo_root / norm
            dst = wt_dir / norm
            if src.exists():
                if not dst.exists() and not dst.is_symlink():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if src.is_dir():
                        shutil.copytree(src, dst)
                    else:
                        shutil.copy2(src, dst)
                managed_paths.append(norm)

        for rel in bootstrap.env_files:
            norm = self._norm_bootstrap_rel(rel)
            if not norm:
                continue
            src = self.repo_root / norm
            dst = wt_dir / norm
            if src.is_file():
                if not dst.exists() and not dst.is_symlink():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                managed_paths.append(norm)

        self._record_worktree_bootstrap_metadata(wt_dir, managed_paths, symlink_paths)

        if bootstrap.commands:
            wt_git_dir = self._linked_worktree_git_dir(wt_dir)
            cmd_digest = hashlib.sha256("\n".join(bootstrap.commands).encode("utf-8")).hexdigest()
            marker = (wt_git_dir / "af-bootstrap-commands.sha256") if wt_git_dir is not None else None
            if marker is not None and marker.is_file() and marker.read_text(encoding="utf-8").strip() == cmd_digest:
                return
            for cmd in bootstrap.commands:
                res = subprocess.run(
                    cmd,
                    shell=True,
                    cwd=str(wt_dir),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if res.returncode != 0:
                    raise GitError(f"worktree_bootstrap command failed ({cmd}): {res.stderr.strip()}")
            if marker is not None:
                marker.write_text(cmd_digest + "\n", encoding="utf-8")

    def _unlink_bootstrap_symlinks(self, wt_dir: Path, symlinks: list[str] | None = None) -> None:
        """Unlink symlinks inside worktree before removal so host dependency dirs are never touched."""
        candidates = list(symlinks or []) + ["node_modules", ".venv"]
        wt_git_dir = self._linked_worktree_git_dir(wt_dir)
        if wt_git_dir is not None:
            sym_file = wt_git_dir / "af-bootstrap-symlinks"
            if sym_file.is_file():
                candidates.extend(line.strip() for line in sym_file.read_text(encoding="utf-8").splitlines() if line.strip())
        for rel in set(candidates):
            p = wt_dir / rel
            if p.is_symlink():
                p.unlink(missing_ok=True)

    def remove_worktree(
        self,
        wt_dir: Path,
        branch: str | None = None,
        symlinks: list[str] | None = None,
        check_occupancy: bool = True,
    ) -> bool:
        """Safely remove a temporary worktree. Returns False if occupied by live processes."""
        if not wt_dir.exists():
            if branch and self.get_ref_sha(f"refs/heads/{branch}"):
                self._run_git(["branch", "-D", branch], check=False)
            return True

        if check_occupancy and find_processes_using_dir(wt_dir):
            return False

        self._unlink_bootstrap_symlinks(wt_dir, symlinks=symlinks)
        res = self._run_git(["worktree", "remove", "--force", str(wt_dir)], check=False)
        if res.returncode != 0 and wt_dir.exists():
            try:
                remove_tree(wt_dir)
            except OSError:
                return False
            self._run_git(["worktree", "prune"], check=False)

        if branch and self.get_ref_sha(f"refs/heads/{branch}"):
            self._run_git(["branch", "-D", branch], check=False)
        return True

    def create_readonly_worktree(self, run_slug: str, step_key: str, seq: int, commit_sha: str) -> Path:
        """Create a detached disposable read-only worktree WITHOUT writable dependency symlinks."""
        safe_step = re.sub(r"[^A-Za-z0-9_-]+", "-", step_key).strip("-")
        wt_dir = self.worktrees_base(run_slug) / f"ro-{safe_step}-{seq}"
        wt_dir.parent.mkdir(parents=True, exist_ok=True)
        if wt_dir.exists():
            self.remove_worktree(wt_dir, check_occupancy=False)
        self._run_git(["worktree", "add", "--detach", str(wt_dir), commit_sha])
        return wt_dir

    # -- Two-Layer Read-Only Post-Verification (TD §5.2) --
    def capture_main_repo_snapshot(self, orig_branch: str) -> MainRepoSnapshot:
        porcelain = self.status_porcelain(self.repo_root)
        orig_sha = None
        if not orig_branch.startswith("detached:"):
            orig_sha = self.get_ref_sha(f"refs/heads/{orig_branch}")
        stats: dict[str, tuple[int, int]] = {}
        for line in porcelain.splitlines():
            if len(line) < 4:
                continue
            rel = line[3:].strip()
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1]
            p = self.repo_root / rel
            try:
                st = p.stat()
                stats[rel] = (st.st_size, st.st_mtime_ns)
            except OSError:
                stats[rel] = (-1, -1)
        return MainRepoSnapshot(
            orig_branch=orig_branch,
            orig_branch_sha=orig_sha,
            porcelain=porcelain,
            dirty_file_stats=stats,
        )

    def verify_readonly_and_cleanup(
        self,
        ro_worktree: Path,
        expected_ro_head: str,
        integration_dir: Path,
        expected_integration_head: str,
        before_snapshot: MainRepoSnapshot,
    ) -> ReadOnlyCheckResult:
        """Layer 1 (hard block) BEFORE removing ro_worktree + Layer 2 (main repo explainable diff)."""
        # Layer 1: check ro_worktree itself & integration HEAD BEFORE removing ro_worktree
        ro_porcelain = self.status_porcelain(ro_worktree)
        ro_dirty_files = [line[3:].strip() for line in ro_porcelain.splitlines() if len(line) >= 4]
        ro_clean = len(ro_dirty_files) == 0
        ro_head = self.get_head_sha(ro_worktree)
        ro_head_ok = ro_head == expected_ro_head
        integ_head = self.get_head_sha(integration_dir)
        integ_head_ok = integ_head == expected_integration_head

        # Remove disposable read-only worktree
        self.remove_worktree(ro_worktree, check_occupancy=False)

        # Layer 2: compare main repo snapshot and orig_branch ref
        after = self.capture_main_repo_snapshot(before_snapshot.orig_branch)
        orig_branch_changed = before_snapshot.orig_branch_sha != after.orig_branch_sha
        main_changes: list[str] = []
        if before_snapshot.porcelain != after.porcelain or before_snapshot.dirty_file_stats != after.dirty_file_stats:
            all_keys = sorted(set(before_snapshot.dirty_file_stats) | set(after.dirty_file_stats))
            for k in all_keys:
                if before_snapshot.dirty_file_stats.get(k) != after.dirty_file_stats.get(k):
                    main_changes.append(k)
            if not main_changes and before_snapshot.porcelain != after.porcelain:
                main_changes.append("<git status changed>")

        return ReadOnlyCheckResult(
            temp_worktree_clean=ro_clean,
            temp_head_unchanged=ro_head_ok,
            integration_head_unchanged=integ_head_ok,
            main_repo_changed=len(main_changes) > 0,
            main_repo_changes=main_changes,
            orig_branch_changed=orig_branch_changed,
            temp_dirty_files=ro_dirty_files,
        )

    # -- Committing, Trailers, Squash Merging, and Targeted Conflict Recovery --
    @staticmethod
    def format_commit_message(subject: str, trailers: dict[str, str]) -> str:
        lines = [subject.strip(), ""]
        for k, v in trailers.items():
            if v is not None and str(v) != "":
                lines.append(f"{k}: {v}")
        return "\n".join(lines) + "\n"

    def commit_all(
        self,
        workdir: Path,
        subject: str,
        trailers: dict[str, str] | None = None,
        paths: list[str] | None = None,
        allow_empty: bool = False,
    ) -> str:
        """Stage specified paths (or all changes) and commit with AgentForge trailers."""
        if paths:
            self._run_git(["add", "--", *paths], cwd=workdir)
        else:
            self._run_git(["add", "-A"], cwd=workdir)

        # Check if anything is staged
        diff_cached = self._run_git(["diff", "--cached", "--quiet"], cwd=workdir, check=False)
        if diff_cached.returncode == 0 and not allow_empty:
            return self.get_head_sha(workdir)

        msg = self.format_commit_message(subject, trailers or {}) if trailers else subject
        cmd = ["commit", "-m", msg]
        if allow_empty:
            cmd.append("--allow-empty")
        self._run_git(
            cmd,
            cwd=workdir,
            env_extra={
                "GIT_AUTHOR_NAME": os.environ.get("GIT_AUTHOR_NAME", "AgentForge"),
                "GIT_AUTHOR_EMAIL": os.environ.get("GIT_AUTHOR_EMAIL", "agentforge@local"),
                "GIT_COMMITTER_NAME": os.environ.get("GIT_COMMITTER_NAME", "AgentForge"),
                "GIT_COMMITTER_EMAIL": os.environ.get("GIT_COMMITTER_EMAIL", "agentforge@local"),
            },
        )
        return self.get_head_sha(workdir)

    def _git_dir_of(self, workdir: Path) -> Path:
        raw = self._run_git(["rev-parse", "--git-dir"], cwd=workdir).stdout.strip()
        p = Path(raw)
        return p if p.is_absolute() else (workdir / p).resolve()

    def cleanup_incomplete_merge(self, integration_dir: Path, merge_added_files: list[str] | None = None) -> None:
        """Targeted cleanup of an incomplete squash merge on integration without blanket `git clean -fd`.

        Resets index/tracked conflicted files to HEAD and removes SQUASH_MSG/MERGE_HEAD plus
        only explicitly known untracked conflict paths introduced by the aborted merge.
        """
        git_dir = self._git_dir_of(integration_dir)
        for marker in ("SQUASH_MSG", "MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"):
            (git_dir / marker).unlink(missing_ok=True)

        # Capture unmerged/conflicted paths before resetting index
        unmerged_res = self._run_git(["diff", "--name-only", "--diff-filter=U"], cwd=integration_dir, check=False)
        conflicted = [p.strip() for p in unmerged_res.stdout.splitlines() if p.strip()]

        # Capture newly added (A) files in index that didn't exist in HEAD
        added_res = self._run_git(["diff", "--cached", "--name-only", "--diff-filter=A"], cwd=integration_dir, check=False)
        staged_added = [p.strip() for p in added_res.stdout.splitlines() if p.strip()]

        # Reset index and tracked files to HEAD (preserves unrelated untracked draft files!)
        self._run_git(["reset", "--hard", "HEAD"], cwd=integration_dir, check=False)

        # Remove untracked files that were added specifically by the aborted squash merge
        to_remove = set(merge_added_files or []) | set(staged_added) | set(conflicted)
        for rel in to_remove:
            # Only remove if not tracked in HEAD
            ls_res = self._run_git(["ls-files", "--error-unmatch", "--", rel], cwd=integration_dir, check=False)
            if ls_res.returncode != 0:
                target = integration_dir / rel
                if target.is_file() or target.is_symlink():
                    target.unlink(missing_ok=True)

    def is_clean_for_merge(self, workdir: Path) -> bool:
        """Return True if tracked files are clean and no untracked files exist outside .agentforge/runs/*/verify/ drafts."""
        porcelain = self.status_porcelain(workdir)
        for line in porcelain.splitlines():
            if not line.strip():
                continue
            status_xy = line[:2]
            path = line[3:].strip()
            if status_xy == "??" and path.startswith(".agentforge/runs/") and "/verify/" in path:
                continue
            return False
        return True

    def squash_merge_to_integration(
        self,
        integration_dir: Path,
        task_branch: str,
        subject: str,
        trailers: dict[str, str],
        pre_commit_hook: callable | None = None,
    ) -> str:
        """Execute a squash merge from task_branch into clean integration_dir with Trailers.

        On conflict: immediately undo only this merge on integration_dir (removing SQUASH_MSG)
        and raise MergeConflictError so conflict resolution happens in the task worktree.
        """
        if not self.is_clean_for_merge(integration_dir):
            raise GitError("Integration worktree must be clean before squash merge")

        # Determine files introduced by task_branch that don't exist in HEAD (for targeted cleanup on conflict)
        head_sha = self.get_head_sha(integration_dir)
        added_on_branch = self._run_git(
            ["diff", "--name-only", "--diff-filter=A", f"{head_sha}...{task_branch}"],
            cwd=integration_dir,
            check=False,
        ).stdout.splitlines()

        merge_res = self._run_git(["merge", "--squash", task_branch], cwd=integration_dir, check=False)
        if merge_res.returncode != 0:
            unmerged = self._run_git(
                ["diff", "--name-only", "--diff-filter=U"], cwd=integration_dir, check=False
            ).stdout.splitlines()
            conflicted = [f.strip() for f in unmerged if f.strip()]
            self.cleanup_incomplete_merge(integration_dir, merge_added_files=[f.strip() for f in added_on_branch if f.strip()])
            raise MergeConflictError(
                f"Squash merge conflict merging {task_branch}: {merge_res.stderr.strip() or merge_res.stdout.strip()}",
                conflicted_files=conflicted,
            )

        if pre_commit_hook is not None:
            pre_commit_hook()

        # Check if squash produced any changes
        diff_cached = self._run_git(["diff", "--cached", "--quiet"], cwd=integration_dir, check=False)
        if diff_cached.returncode == 0:
            # Clean SQUASH_MSG if empty merge
            git_dir = self._git_dir_of(integration_dir)
            (git_dir / "SQUASH_MSG").unlink(missing_ok=True)
            return self.get_head_sha(integration_dir)

        msg = self.format_commit_message(subject, trailers)
        self._run_git(
            ["commit", "-m", msg],
            cwd=integration_dir,
            env_extra={
                "GIT_AUTHOR_NAME": os.environ.get("GIT_AUTHOR_NAME", "AgentForge"),
                "GIT_AUTHOR_EMAIL": os.environ.get("GIT_AUTHOR_EMAIL", "agentforge@local"),
                "GIT_COMMITTER_NAME": os.environ.get("GIT_COMMITTER_NAME", "AgentForge"),
                "GIT_COMMITTER_EMAIL": os.environ.get("GIT_COMMITTER_EMAIL", "agentforge@local"),
            },
        )
        # Ensure no leftover SQUASH_MSG
        git_dir = self._git_dir_of(integration_dir)
        (git_dir / "SQUASH_MSG").unlink(missing_ok=True)
        return self.get_head_sha(integration_dir)

    def start_task_side_conflict_merge(self, task_worktree: Path, integration_head_sha: str) -> bool:
        """Merge latest integration HEAD into task worktree. Returns True if clean, False if conflicts remain."""
        res = self._run_git(["merge", "--no-edit", integration_head_sha], cwd=task_worktree, check=False)
        return res.returncode == 0

    # -- Trailer Parsing & History Queries --
    @staticmethod
    def _parse_trailers(body: str) -> dict[str, str]:
        trailers: dict[str, str] = {}
        for line in body.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                k = k.strip()
                if k.startswith("AgentForge-"):
                    trailers[k] = v.strip()
        return trailers

    def list_commits(self, rev_range: str, workdir: Path) -> list[CommitInfo]:
        """Return CommitInfo list (newest first) for the given rev_range."""
        sep = "\x1e"
        field_sep = "\x1f"
        res = self._run_git(
            ["log", f"--format=%H{field_sep}%s{field_sep}%b{sep}", rev_range],
            cwd=workdir,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return []
        commits: list[CommitInfo] = []
        for raw in res.stdout.split(sep):
            raw = raw.strip()
            if not raw:
                continue
            parts = raw.split(field_sep, 2)
            sha = parts[0].strip()
            subject = parts[1].strip() if len(parts) > 1 else ""
            body = parts[2] if len(parts) > 2 else ""
            commits.append(
                CommitInfo(
                    sha=sha,
                    subject=subject,
                    body=body,
                    trailers=self._parse_trailers(body),
                )
            )
        return commits

    def find_commit_by_merge_id(
        self,
        integration_dir: Path,
        base_commit_sha: str,
        run_id: str,
        merge_id: str,
    ) -> CommitInfo | None:
        """Exact crash-window lookup by AgentForge-Run + AgentForge-Merge-Id (TD §6.3)."""
        commits = self.list_commits(f"{base_commit_sha}..HEAD", integration_dir)
        for c in commits:
            if (
                c.trailers.get("AgentForge-Run") == run_id
                and c.trailers.get("AgentForge-Merge-Id") == merge_id
            ):
                return c
        return None

    async def run_git_async(self, args: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=str(cwd or self.repo_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            close_fds=True,
        )
        stdout, stderr = await proc.communicate()
        return proc.returncode or 0, stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")
