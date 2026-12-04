"""WorkspaceResolver: maps logical project_id to local repository root (keeps host paths out of control-plane DTOs)."""

from __future__ import annotations

import hashlib
from pathlib import Path

from agentforge.kernel.store import ProjectRecord, StateStore, utc_now_iso


def make_project_id(repo_root: Path) -> str:
    resolved = str(repo_root.resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]
    return f"proj_{digest}"


class WorkspaceResolver:
    """Resolves logical project_id to host filesystem paths strictly inside the executor."""

    def __init__(self, store: StateStore) -> None:
        self.store = store

    def register_workspace(self, repo_root: Path) -> ProjectRecord:
        resolved = repo_root.resolve()
        pid = make_project_id(resolved)
        existing = self.store.get_project(pid)
        if existing is not None:
            return existing
        rec = ProjectRecord(
            project_id=pid,
            name=resolved.name,
            local_root_path=str(resolved),
            created_at=utc_now_iso(),
        )
        self.store.upsert_project(rec)
        return rec

    def resolve_repo_root(self, project_id: str) -> Path:
        rec = self.store.get_project(project_id)
        if rec is None:
            raise KeyError(f"Unknown project_id: {project_id}")
        return Path(rec.local_root_path).resolve()

    def list_projects(self) -> list[dict[str, str]]:
        """Return logical project descriptors WITHOUT exposing host absolute paths."""
        return [
            {
                "project_id": p.project_id,
                "name": p.name,
                "created_at": p.created_at,
            }
            for p in self.store.list_projects()
        ]
