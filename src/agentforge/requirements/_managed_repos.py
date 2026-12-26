"""Managed repository registration, recovery and immutable requirement snapshots."""
from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from agentforge.kernel import remote_git
from agentforge.kernel.filesystem import remove_tree
from agentforge.kernel.lock import find_processes_using_dir
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.storage import require_storage, storage_status
from agentforge.kernel.store import EventLog, new_id, utc_now_iso
from agentforge.requirements.models import (
    BusinessProject,
    Candidate,
    CandidateRequest,
    Identifier,
    Repository,
)


class ManagedRepoRequest(BaseModel):
    repo_id: Identifier
    remote: str
    branch: str = "main"


class ManagedRepo(BaseModel):
    managed_repo_id: Identifier
    project_id: Identifier
    repo_id: Identifier
    remote: str
    branch: str
    status: Literal["provisioning", "ready", "error", "repair_required"] = "provisioning"
    last_fetch_at: str | None = None
    last_fetch_result: Literal["success", "error"] | None = None
    error: str = ""
    created_by: str = "local"
    created_at: str = Field(default_factory=utc_now_iso)
    vcs_provider: Literal["github", "git"] = "git"
    checkout_identity: str | None = None
    temporary_identity: str | None = None
    cleanup_identity: str | None = None
    last_cleanup_identity: str | None = None


class RepositoryConflict(ValueError):
    """Registration or operation conflicts with persisted repository identity."""


def _owned_directory(path: Path) -> str | None:
    """Stable identity across rename and writes, not simply a pathname."""
    try:
        if path.resolve() != path or path.is_symlink() or path.is_junction() or not path.is_dir():
            return None
        info = path.stat()
        if not info.st_ino:
            return None
        return f"{info.st_dev}:{info.st_ino}"
    except OSError:
        return None


def _cleanup_identity(path: Path) -> str | None:
    identity = _owned_directory(path)
    if identity:
        try:
            return f"{identity}:{path.stat().st_ctime_ns}"
        except OSError:
            pass
    return None


def _check_directory_chain(root: Path, path: Path) -> None:
    if not path.is_relative_to(root):
        raise RepositoryConflict("Managed repository path outside its root")
    for component in [root, *reversed([p for p in path.parents if p.is_relative_to(root) and p != root]), path]:
        if component.is_symlink() or component.is_junction() or (component.exists() and not component.is_dir()):
            raise RepositoryConflict("Managed repository path contains a link or non-directory")
    if path.resolve() != path:
        raise RepositoryConflict("Managed repository path is redirected")


class ManagedRepositoryMixin:
    def _managed_root(self) -> Path:
        configured = os.environ.get("AGENTFORGE_REPO_ROOT")
        if not configured:
            raise ValueError("Set AGENTFORGE_REPO_ROOT before using managed repositories")
        root = Path(configured).expanduser().resolve()
        result = root / "managed"
        _check_directory_chain(root, result)
        return result

    def _managed_path(self, item: ManagedRepo) -> Path:
        root = self._managed_root()
        path = root / item.project_id / item.managed_repo_id
        _check_directory_chain(root, path)
        return path

    def _repo_lock(self, item: ManagedRepo):
        return remote_git.repository_lock(self.store.root / "managed_locks" / f"{item.managed_repo_id}.lock")

    def _project_lock(self, project_id: str):
        return remote_git.repository_lock(self.store.root / "managed_locks" / f"project-{project_id}.lock")

    def _managed_event(self, item: ManagedRepo, operation: str, actor: str, **payload) -> None:
        EventLog(self.store.root / "managed_repositories" / item.managed_repo_id / "events.jsonl",
                 run_id=item.managed_repo_id).append(
            f"managed_repository.{operation}",
            {"actor": actor, "project_id": item.project_id, "repo_id": item.repo_id, **payload},
        )

    def managed_repositories(self, project_id: str) -> list[ManagedRepo]:
        self.store.get_project(project_id)
        with self.store.connect() as conn:
            rows = conn.execute("SELECT payload FROM managed_repositories WHERE project_id=? ORDER BY repo_id", (project_id,)).fetchall()
        return [ManagedRepo.model_validate_json(row[0]) for row in rows]

    def _managed(self, project_id: str, repo_id: str) -> ManagedRepo:
        for item in self.managed_repositories(project_id):
            if item.repo_id == repo_id:
                return item
        raise KeyError("Unknown managed repository")

    def _save_managed(self, item: ManagedRepo) -> None:
        with self.store.connect(write=True) as conn:
            conn.execute("UPDATE managed_repositories SET payload=? WHERE id=?", (item.model_dump_json(), item.managed_repo_id))

    def reserve_managed(self, project_id: str, request: ManagedRepoRequest, actor: str = "local") -> ManagedRepo:
        remote = remote_git.canonical_remote(request.remote)
        branch = remote_git.branch_ref(request.branch)
        target_root = self._managed_root()
        self.store.get_project(project_id)  # validate persisted ID before constructing lock path
        with self._project_lock(project_id):
            project = self.store.get_project(project_id)
            try:
                item = self._managed(project_id, request.repo_id)
                if (item.remote, item.branch) != (remote, branch):
                    raise RepositoryConflict("Managed repository identity is immutable")
                return item
            except KeyError:
                if any(repo.repo_id == request.repo_id for repo in project.repositories):
                    raise RepositoryConflict("Repository ID already registered") from None
            require_storage(target_root)
            require_storage(self.store.root)
            item = ManagedRepo(
                managed_repo_id=new_id("repo"), project_id=project_id, repo_id=request.repo_id,
                remote=remote, branch=branch, created_by=actor,
                vcs_provider="github" if urlsplit(remote).hostname == "github.com" else "git",
            )
            with self.store.connect(write=True) as conn:
                conn.execute("INSERT INTO managed_repositories VALUES (?, ?, ?, ?)",
                             (item.managed_repo_id, project_id, item.repo_id, item.model_dump_json()))
            self._managed_event(item, "registered", actor)
            return item

    def _complete_managed(self, item: ManagedRepo, target: Path) -> None:
        if not item.checkout_identity or _owned_directory(target) != item.checkout_identity:
            raise RepositoryConflict("Managed checkout directory identity changed")
        remote_git.validate_checkout(target, item.remote)
        remote_git.git(target, "rev-parse", "--verify", f"refs/remotes/origin/{item.branch}^{{commit}}")
        with self._project_lock(item.project_id):
            with self.store.connect(write=True) as conn:
                row = conn.execute("SELECT payload FROM business_projects WHERE id=?", (item.project_id,)).fetchone()
                project = BusinessProject.model_validate_json(row[0])
                existing = next((r for r in project.repositories if r.repo_id == item.repo_id), None)
                if existing is not None:
                    if (existing.managed_repo_id != item.managed_repo_id or existing.path != target
                            or existing.remote != item.remote or existing.source_mode != "managed"):
                        raise RepositoryConflict("Project repository binding changed")
                else:
                    project.repositories.append(Repository(repo_id=item.repo_id, path=target, base_ref=item.branch,
                        source_mode="managed", managed_repo_id=item.managed_repo_id, remote=item.remote))
                item.status = "ready"
                item.error = ""
                item.cleanup_identity = None
                item.temporary_identity = None
                conn.execute("UPDATE business_projects SET payload=? WHERE id=?", (project.model_dump_json(), item.project_id))
                conn.execute("UPDATE managed_repositories SET payload=? WHERE id=?", (item.model_dump_json(), item.managed_repo_id))

    def clone_managed(self, project_id: str, request: ManagedRepoRequest, actor: str = "local") -> ManagedRepo:
        reserved = self.reserve_managed(project_id, request, actor)
        return self.clone_reserved(reserved, actor)

    def clone_reserved(self, reserved: ManagedRepo, actor: str) -> ManagedRepo:
        with self._repo_lock(reserved):
            item = self._managed(reserved.project_id, reserved.repo_id)
            if item.managed_repo_id != reserved.managed_repo_id:
                raise RepositoryConflict("登记已变化，请刷新仓库列表。")
            target = self._managed_path(item)
            temporary = target.with_name(target.name + ".clone")
            _check_directory_chain(self._managed_root(), temporary)
            try:
                quarantine = temporary.with_name(temporary.name + ".cleanup")
                if quarantine.exists() or quarantine.is_symlink() or quarantine.is_junction():
                    raise RepositoryConflict("Unresolved cleanup quarantine; manual repair required")
                if target.exists():
                    # Only a rename previously recorded under this exact managed ID may resume.
                    if find_processes_using_dir(temporary):
                        raise RepositoryConflict("Previous clone process is still active")
                    self._complete_managed(item, target)
                    return item
                if item.checkout_identity:
                    raise RepositoryConflict("Recorded checkout is missing; manual repair required")
                if temporary.exists():
                    if find_processes_using_dir(temporary):
                        raise RepositoryConflict("Previous clone process is still active")
                    if _owned_directory(temporary) != item.temporary_identity or not item.temporary_identity:
                        raise RepositoryConflict("Unknown temporary checkout identity; manual repair required")
                    raise ValueError("Failed clone exists; clean it before retrying")
                require_storage(self.store.root)
                require_storage(target.parent)
                target.parent.mkdir(parents=True, exist_ok=True)
                _check_directory_chain(self._managed_root(), temporary)
                temporary.mkdir(exist_ok=False)
                item.status = "provisioning"
                item.error = ""
                item.cleanup_identity = None
                item.last_cleanup_identity = None
                item.temporary_identity = _owned_directory(temporary)
                if not item.temporary_identity:
                    raise RepositoryConflict("Cannot establish temporary checkout identity")
                self._save_managed(item)
                remote_git.clone(item.remote, item.branch, temporary)
                if _owned_directory(temporary) != item.temporary_identity or target.exists():
                    raise RepositoryConflict("Managed destination identity changed during clone")
                item.checkout_identity = item.temporary_identity
                item.last_fetch_at = utc_now_iso()
                item.last_fetch_result = "success"
                # Persist before atomic rename, so a restart knows which directory is ours.
                self._save_managed(item)
                temporary.rename(target)
                self._complete_managed(item, target)
                self._managed_event(item, "cloned", actor, status=item.status)
            except (OSError, ValueError, RuntimeError) as exc:
                self._record_clone_failure(item, target, temporary, exc)
                self._managed_event(item, "clone_failed", actor, status=item.status, error=item.error)
                raise
        return item

    def _record_clone_failure(self, item: ManagedRepo, target: Path, temporary: Path, exc: Exception) -> None:
        item.cleanup_identity = None
        owned_temp = bool(item.temporary_identity and _owned_directory(temporary) == item.temporary_identity)
        quarantine = temporary.with_name(temporary.name + ".cleanup")
        if (target.exists() or quarantine.exists() or quarantine.is_symlink() or quarantine.is_junction()
                or (temporary.exists() and not owned_temp) or (item.checkout_identity and not owned_temp)):
            item.status = "repair_required"
        elif owned_temp and find_processes_using_dir(temporary):
            item.status = "provisioning"
        else:
            item.status = "error"
            if owned_temp:
                item.checkout_identity = None
                item.cleanup_identity = _cleanup_identity(temporary)
        item.error = redact_text(str(exc))[:600]
        self._save_managed(item)

    def recover_managed(self) -> None:
        """Recover local facts only; do not issue fresh network requests during startup."""
        for project in self.store.projects():
            for item in self.managed_repositories(project.project_id):
                if item.status != "provisioning":
                    continue
                try:
                    with self._repo_lock(item):
                        item = self._managed(project.project_id, item.repo_id)
                        if item.status != "provisioning":
                            continue
                        target = self._managed_path(item)
                        temporary = target.with_name(target.name + ".clone")
                        _check_directory_chain(self._managed_root(), temporary)
                        try:
                            if target.exists():
                                self._complete_managed(item, target)
                            elif (item.checkout_identity and _owned_directory(temporary) == item.checkout_identity
                                  and not find_processes_using_dir(temporary)):
                                remote_git.validate_checkout(temporary, item.remote)
                                temporary.rename(target)
                                self._complete_managed(item, target)
                            else:
                                raise ValueError("Clone interrupted; clean the failed directory or retry")
                        except (OSError, ValueError, RuntimeError) as exc:
                            self._record_clone_failure(item, target, temporary, exc)
                        self._managed_event(item, "recovered", "recovery", status=item.status)
                except (OSError, ValueError, RuntimeError):
                    # Another active operation or unavailable root: preserve for later retry.
                    continue

    def _validate_ready(self, item: ManagedRepo) -> Path:
        if item.status != "ready":
            raise RepositoryConflict("Managed repository is not ready")
        path = self._managed_path(item)
        if not item.checkout_identity or _owned_directory(path) != item.checkout_identity:
            raise RepositoryConflict("Managed repository checkout identity changed")
        return path

    def validate_frozen_checkout(self, repo: Repository) -> None:
        if repo.source_mode != "managed":
            return
        with self.store.connect() as conn:
            row = conn.execute("SELECT payload FROM managed_repositories WHERE id=?", (repo.managed_repo_id,)).fetchone()
        if row is None:
            raise RepositoryConflict("Frozen managed repository identity is unavailable")
        item = ManagedRepo.model_validate_json(row[0])
        if (item.repo_id != repo.repo_id or item.remote != repo.remote
                or self._validate_ready(item) != repo.path):
            raise RepositoryConflict("Frozen managed repository identity changed")

    def fetch_managed(self, project_id: str, repo_id: str, branch: str | None = None, actor: str = "local") -> dict:
        item = self._managed(project_id, repo_id)
        with self._repo_lock(item):
            item = self._managed(project_id, repo_id)
            sha = self._fetch_locked(item, branch or item.branch)
            self._managed_event(item, "fetched", actor, branch=branch or item.branch, sha=sha)
            return {"repository": item, "sha": sha}

    def _fetch_locked(self, item: ManagedRepo, branch: str) -> str:
        try:
            path = self._validate_ready(item)
            sha = remote_git.fetch(path, item.remote, branch)
            item.last_fetch_at = utc_now_iso()
            item.last_fetch_result = "success"
            item.error = ""
        except (OSError, ValueError, RuntimeError) as exc:
            item.last_fetch_result = "error"
            item.error = redact_text(str(exc))[:600]
            self._save_managed(item)
            raise
        self._save_managed(item)
        return sha

    def list_managed_branches(self, project_id: str, repo_id: str) -> dict[str, str]:
        item = self._managed(project_id, repo_id)
        with self._repo_lock(item):
            item = self._managed(project_id, repo_id)
            return remote_git.branches(self._validate_ready(item), item.remote)

    def cleanup_managed(self, project_id: str, repo_id: str, identity: str, actor: str = "local") -> ManagedRepo:
        item = self._managed(project_id, repo_id)
        with self._repo_lock(item):
            item = self._managed(project_id, repo_id)
            if item.status != "error" or self._managed_path(item).exists():
                raise RepositoryConflict("Only failed temporary clones can be cleaned")
            path = self._managed_path(item).with_name(item.managed_repo_id + ".clone")
            quarantine = path.with_name(path.name + ".cleanup")
            if (item.last_cleanup_identity == identity and item.cleanup_identity is None
                    and not path.exists() and not path.is_symlink() and not path.is_junction()
                    and not quarantine.exists() and not quarantine.is_symlink() and not quarantine.is_junction()):
                return item
            owned = item.temporary_identity
            if not owned or owned != _owned_directory(path) or identity != item.cleanup_identity or identity != _cleanup_identity(path):
                raise RepositoryConflict("Failed clone identity changed; refresh before cleanup")
            if quarantine.exists() or quarantine.is_symlink() or quarantine.is_junction():
                raise RepositoryConflict("Cleanup quarantine already exists; manual repair required")
            if find_processes_using_dir(path):
                raise RepositoryConflict("Cannot prove failed clone is safe to remove")

            def fail_walk(exc):
                raise exc

            for directory, dirs, files in os.walk(path, followlinks=False, onerror=fail_walk):
                for name in [*dirs, *files]:
                    child = Path(directory) / name
                    info = child.lstat()
                    if (child.is_symlink() or child.is_junction()
                            or (not stat.S_ISDIR(info.st_mode)
                                and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
                        raise RepositoryConflict("Cleanup rejected: temporary clone contains a link or special file")
            if _cleanup_identity(path) != identity or find_processes_using_dir(path):
                raise RepositoryConflict("Failed clone changed during cleanup")
            before = storage_status(path)["free_bytes"]
            self._managed_event(item, "cleanup_started", actor, identity=identity, free_bytes=before)
            # Rename out of the reusable checkout path; if the root was swapped,
            # preserve the unexpected object rather than deleting it.
            path.rename(quarantine)
            try:
                if _owned_directory(quarantine) != owned or find_processes_using_dir(quarantine):
                    raise RepositoryConflict("Failed clone changed ownership or is active")
                remove_tree(quarantine)
                item.cleanup_identity = None
                item.last_cleanup_identity = identity
                item.temporary_identity = None
                self._save_managed(item)
                self._managed_event(item, "cleanup_completed", actor, free_bytes=storage_status(path.parent)["free_bytes"])
            except (OSError, ValueError, RuntimeError) as exc:
                item.status = "repair_required"
                item.error = redact_text(str(exc))[:600]
                item.cleanup_identity = None
                self._save_managed(item)
                self._managed_event(item, "cleanup_failed", actor, error=item.error)
                raise
            return item

    def withdraw_failed_clone(self, project_id: str, repo_id: str, expected_id: str, actor: str) -> None:
        """Retire only a failed registration. Never delete or repoint any files here."""
        item = self._managed(project_id, repo_id)
        with self._repo_lock(item), self._project_lock(project_id):
            current = self._managed(project_id, repo_id)
            if (current.managed_repo_id != item.managed_repo_id or expected_id != current.managed_repo_id
                    or current.status != "error" or current.checkout_identity
                    or current.cleanup_identity or current.temporary_identity):
                raise RepositoryConflict("仅允许撤销已清理、未绑定的失败登记，请刷新后检查。")
            target = self._managed_path(current)
            for suffix in ("", ".clone", ".clone.cleanup"):
                path = target.with_name(target.name + suffix)
                _check_directory_chain(self._managed_root(), path)
                if path.exists() or find_processes_using_dir(path):
                    raise RepositoryConflict("仓库目录仍存在或正被占用，不能撤销。")
            with self.store.connect(write=True) as conn:
                for table, field in (("business_projects", "repositories"), ("requirements", "candidates")):
                    if conn.execute(
                        f"SELECT 1 FROM {table}, json_each(payload,'$.{field}') AS r "
                        "WHERE json_extract(r.value,'$.managed_repo_id')=? LIMIT 1", (expected_id,),
                    ).fetchone():
                        raise RepositoryConflict("该登记已被项目或历史需求引用。")
                conn.execute("DELETE FROM managed_repositories WHERE id=? AND project_id=? AND repo_id=?",
                             (expected_id, project_id, repo_id))
            self._managed_event(current, "withdrawn", actor)

    def validate_managed_binding(self, project_id: str, repo: Repository) -> Repository:
        if repo.source_mode == "managed":
            item = self._managed(project_id, repo.repo_id)
            path = self._validate_ready(item)
            if (item.managed_repo_id != repo.managed_repo_id or path != repo.path
                    or item.remote != repo.remote or repo.base_ref != item.branch):
                raise RepositoryConflict("Invalid or stale managed repository binding")
            return repo.model_copy(update={"path": path})
        try:
            existing = self._managed(project_id, repo.repo_id)
        except KeyError:
            existing = None
        if existing is not None or repo.managed_repo_id or repo.remote:
            raise RepositoryConflict("Local repository cannot claim reserved managed identity")
        root = os.environ.get("AGENTFORGE_REPO_ROOT")
        if root and repo.path.resolve().is_relative_to(self._managed_root()):
            raise RepositoryConflict("Managed directories cannot be registered as local repositories")
        return repo

    @contextmanager
    def _freeze_pins(self, req_id: str) -> Iterator[list[tuple[ManagedRepo, str, str]]]:
        pins: list[tuple[ManagedRepo, str, str]] = []
        try:
            yield pins
        except Exception:
            try:
                self.store.get(req_id)
            except KeyError:
                for item, name, sha in reversed(pins):
                    with suppress(OSError, ValueError, RuntimeError), self._repo_lock(item):
                        remote_git.unpin(self._validate_ready(item), req_id, name, sha)
            # If persistence is uncertain, preserve the pins.
            raise

    def freeze_managed(self, project_id: str, repo: Repository, selection: CandidateRequest,
                       role: str, verify: bool, req_id: str, pins: list[tuple[ManagedRepo, str, str]]) -> Candidate:
        item = self._managed(project_id, repo.repo_id)
        with self._repo_lock(item):
            item = self._managed(project_id, repo.repo_id)
            path = self._validate_ready(item)
            if item.managed_repo_id != repo.managed_repo_id or item.remote != repo.remote or path != repo.path:
                raise RepositoryConflict("Frozen managed repository binding changed")
            base_ref = remote_git.branch_ref(selection.base_ref or item.branch)
            base = self._fetch_locked(item, base_ref)
            if selection.expected_base_commit_sha and selection.expected_base_commit_sha != base:
                raise RepositoryConflict("Remote base branch changed after preview; refresh and confirm")
            remote_git.pin(path, req_id, "base", base)
            pins.append((item, "base", base))
            target_ref = None
            target = None
            if verify:
                target_ref = remote_git.branch_ref(selection.target_ref or item.branch)
                # Same branch: do not freeze two different versions during a concurrent remote push.
                target = base if target_ref == base_ref else self._fetch_locked(item, target_ref)
                if selection.expected_target_commit_sha and selection.expected_target_commit_sha != target:
                    raise RepositoryConflict("Remote target branch changed after preview; refresh and confirm")
                remote_git.pin(path, req_id, "target", target)
                pins.append((item, "target", target))
            return Candidate(repo_id=item.repo_id, path=path, base_ref=base_ref, base_commit_sha=base,
                             target_ref=target_ref, target_commit_sha=target, role=role,
                             source_mode="managed", managed_repo_id=item.managed_repo_id,
                             remote=item.remote, description=repo.description,
                             fetched_at=item.last_fetch_at)
