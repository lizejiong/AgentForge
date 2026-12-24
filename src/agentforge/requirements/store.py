"""Local SQLite storage for requirement records, business projects, and E2E acceptance evidence."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from agentforge.requirements._e2e_store import RequirementE2eStoreMixin
from agentforge.requirements.models import BusinessProject, RequirementRecord


class RequirementStore(RequirementE2eStoreMixin):
    def __init__(self, root: Path | None = None) -> None:
        self.root = (
            (root or Path(os.environ.get("AGENTFORGE_HUB", Path.home() / ".agentforge" / "hub")))
            .expanduser()
            .resolve()
        )
        self.db_path = self.root / "requirements.db"
        self.root.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
        with self.connect(write=True) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS business_projects (id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
            conn.execute("CREATE TABLE IF NOT EXISTS managed_repositories (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, repo_id TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(project_id,repo_id))")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS requirements (id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS e2e_runs (
                    requirement_id TEXT NOT NULL,
                    e2e_run_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    summary_json TEXT NOT NULL,
                    detail_json TEXT,
                    PRIMARY KEY (requirement_id, e2e_run_id),
                    UNIQUE(requirement_id, sequence)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_e2e_runs_req_seq ON e2e_runs (requirement_id, sequence)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS e2e_waivers (
                    waiver_id TEXT PRIMARY KEY,
                    requirement_id TEXT NOT NULL,
                    snapshot_digest TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    payload TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_e2e_waivers_req ON e2e_waivers (requirement_id)"
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_e2e_waivers_active_snapshot
                    ON e2e_waivers (requirement_id, snapshot_digest)
                    WHERE is_active = 1
                """
            )

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db_path, timeout=15)) as conn, conn:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn

    def projects(self) -> list[BusinessProject]:
        with self.connect() as conn:
            rows = conn.execute("SELECT payload FROM business_projects ORDER BY id").fetchall()
        return [BusinessProject.model_validate_json(row[0]) for row in rows]

    def get_project(self, project_id: str) -> BusinessProject:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT payload FROM business_projects WHERE id = ?", (project_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown business project: {project_id}")
        return BusinessProject.model_validate_json(row[0])

    def save_project(self, project: BusinessProject) -> BusinessProject:
        with self.connect(write=True) as conn:
            # Even specialized configuration writers must not overwrite a
            # managed binding concurrently published by clone completion.
            row = conn.execute("SELECT payload FROM business_projects WHERE id=?", (project.project_id,)).fetchone()
            existing = BusinessProject.model_validate_json(row[0]) if row else None
            new = {repo.repo_id: repo for repo in project.repositories}
            if existing is not None:
                for current in existing.repositories:
                    replacement = new.get(current.repo_id)
                    if current.source_mode == "managed" and (
                        replacement is None
                        or replacement.source_mode != "managed"
                        or replacement.managed_repo_id != current.managed_repo_id
                        or replacement.path != current.path
                        or replacement.remote != current.remote
                        or replacement.base_ref != current.base_ref
                    ):
                        raise ValueError("Project managed bindings changed; reload the project and retry")
            reserved = conn.execute(
                "SELECT repo_id FROM managed_repositories WHERE project_id=?",
                (project.project_id,),
            ).fetchall()
            if any(repo_id in new and new[repo_id].source_mode != "managed" for (repo_id,) in reserved):
                raise ValueError("Repository identifier reserved for a managed checkout")
            conn.execute(
                "INSERT INTO business_projects VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET payload = excluded.payload",
                (project.project_id, project.model_dump_json()),
            )
        return project

    def update_project(self, project_id: str, **updates) -> BusinessProject:
        # Only the indicated fields change; reread within the same write transaction.
        with self.connect(write=True) as conn:
            row = conn.execute("SELECT payload FROM business_projects WHERE id=?", (project_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown business project: {project_id}")
            if set(updates) - {"e2e_config", "external_resources"}:
                raise ValueError("Repository registration is not a project setting")
            project = BusinessProject.model_validate_json(row[0]).model_copy(update=updates)
            conn.execute("UPDATE business_projects SET payload=? WHERE id=?", (project.model_dump_json(), project_id))
            return project

    def create(self, record: RequirementRecord, *, side_effect=None) -> RequirementRecord:
        with self.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO requirements VALUES (?, ?)",
                (record.requirement_id, record.model_dump_json()),
            )
            if side_effect is not None:
                side_effect(conn, record)
        return record

    def get(self, requirement_id: str) -> RequirementRecord:
        with self.connect() as conn:
            return self._load(conn, requirement_id)

    def list(self) -> list[RequirementRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT payload FROM requirements ORDER BY json_extract(payload, '$.created_at') DESC"
            ).fetchall()
        return [RequirementRecord.model_validate_json(row[0]) for row in rows]

    def update(
        self, requirement_id: str, update: Callable[[RequirementRecord], None], *,
        side_effect: Callable[[sqlite3.Connection, RequirementRecord], None] | None = None,
    ) -> RequirementRecord:
        with self.connect(write=True) as conn:
            record = self._load(conn, requirement_id)
            update(record)
            conn.execute(
                "UPDATE requirements SET payload = ? WHERE id = ?",
                (record.model_dump_json(), requirement_id),
            )
            if side_effect is not None:
                side_effect(conn, record)
        return record

    @staticmethod
    def _load(conn: sqlite3.Connection, requirement_id: str) -> RequirementRecord:
        row = conn.execute(
            "SELECT payload FROM requirements WHERE id = ?", (requirement_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Requirement not found: {requirement_id}")
        return RequirementRecord.model_validate_json(row[0])

    def find_run(self, run_id: str) -> tuple[RequirementRecord, str] | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT requirements.payload, child.key FROM requirements,
                   json_each(requirements.payload, '$.run_ids') AS child WHERE child.value = ?""",
                (run_id,),
            ).fetchone()
        return (RequirementRecord.model_validate_json(row[0]), row[1]) if row else None

    # --- E2E Acceptance Runs & Waivers ---

