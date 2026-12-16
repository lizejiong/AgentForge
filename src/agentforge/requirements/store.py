"""Local SQLite storage for requirement records, business projects, and E2E acceptance evidence."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from agentforge.e2e.models import E2eRunDetail, E2eRunSummary, E2eWaiverRecord
from agentforge.requirements.models import BusinessProject, RequirementRecord


class RequirementStore:
    def __init__(self, root: Path | None = None) -> None:
        self.root = (
            (root or Path(os.environ.get("AGENTFORGE_HUB", Path.home() / ".agentforge" / "hub")))
            .expanduser()
            .resolve()
        )
        self.db_path = self.root / "requirements.db"
        self.root.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS business_projects (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS requirements (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS e2e_runs (
                    e2e_run_id TEXT PRIMARY KEY,
                    requirement_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    summary_json TEXT NOT NULL,
                    detail_json TEXT,
                    UNIQUE(requirement_id, sequence)
                );
                CREATE INDEX IF NOT EXISTS idx_e2e_runs_req_seq
                    ON e2e_runs (requirement_id, sequence);
                CREATE TABLE IF NOT EXISTS e2e_waivers (
                    waiver_id TEXT PRIMARY KEY,
                    requirement_id TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_e2e_waivers_req
                    ON e2e_waivers (requirement_id);
            """)

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db_path, timeout=5)) as conn, conn:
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
            conn.execute(
                "INSERT INTO business_projects VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET payload = excluded.payload",
                (project.project_id, project.model_dump_json()),
            )
        return project

    def create(self, record: RequirementRecord) -> RequirementRecord:
        with self.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO requirements VALUES (?, ?)",
                (record.requirement_id, record.model_dump_json()),
            )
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
        self, requirement_id: str, update: Callable[[RequirementRecord], None]
    ) -> RequirementRecord:
        with self.connect(write=True) as conn:
            record = self._load(conn, requirement_id)
            update(record)
            conn.execute(
                "UPDATE requirements SET payload = ? WHERE id = ?",
                (record.model_dump_json(), requirement_id),
            )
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

    def next_e2e_sequence(self, requirement_id: str) -> int:
        with self.connect() as conn:
            self._load(conn, requirement_id)
            row = conn.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM e2e_runs WHERE requirement_id = ?",
                (requirement_id,),
            ).fetchone()
        return int(row[0]) if row else 1

    def save_e2e_run(
        self,
        summary: E2eRunSummary,
        detail: E2eRunDetail | None = None,
        *,
        assign_sequence: bool = False,
    ) -> E2eRunSummary:
        with self.connect(write=True) as conn:
            self._load(conn, summary.requirement_id)
            to_save = summary
            if assign_sequence:
                row = conn.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM e2e_runs WHERE requirement_id = ?",
                    (summary.requirement_id,),
                ).fetchone()
                next_seq = int(row[0]) if row else 1
                to_save = summary.model_copy(update={"sequence": next_seq})
            detail_json = detail.model_dump_json() if detail is not None else None
            conn.execute(
                """
                INSERT INTO e2e_runs (e2e_run_id, requirement_id, sequence, summary_json, detail_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(e2e_run_id) DO UPDATE SET
                    sequence = excluded.sequence,
                    summary_json = excluded.summary_json,
                    detail_json = COALESCE(excluded.detail_json, e2e_runs.detail_json)
                """,
                (
                    to_save.e2e_run_id,
                    to_save.requirement_id,
                    to_save.sequence,
                    to_save.model_dump_json(),
                    detail_json,
                ),
            )
        return to_save

    def list_e2e_runs(self, requirement_id: str) -> list[E2eRunSummary]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT summary_json FROM e2e_runs WHERE requirement_id = ? ORDER BY sequence ASC",
                (requirement_id,),
            ).fetchall()
        return [E2eRunSummary.model_validate_json(row[0]) for row in rows]

    def get_e2e_run(
        self, requirement_id: str, e2e_run_id: str
    ) -> tuple[E2eRunSummary, E2eRunDetail | None]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT summary_json, detail_json FROM e2e_runs WHERE requirement_id = ? AND e2e_run_id = ?",
                (requirement_id, e2e_run_id),
            ).fetchone()
        if row is None:
            raise KeyError(f"E2E run not found: {e2e_run_id}")
        summary = E2eRunSummary.model_validate_json(row[0])
        detail = E2eRunDetail.model_validate_json(row[1]) if row[1] else None
        return summary, detail

    def save_e2e_waiver(self, waiver: E2eWaiverRecord) -> E2eWaiverRecord:
        with self.connect(write=True) as conn:
            self._load(conn, waiver.requirement_id)
            conn.execute(
                """
                INSERT INTO e2e_waivers (waiver_id, requirement_id, payload)
                VALUES (?, ?, ?)
                ON CONFLICT(waiver_id) DO UPDATE SET payload = excluded.payload
                """,
                (waiver.waiver_id, waiver.requirement_id, waiver.model_dump_json()),
            )
        return waiver

    def list_e2e_waivers(self, requirement_id: str) -> list[E2eWaiverRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT payload FROM e2e_waivers WHERE requirement_id = ? ORDER BY rowid ASC",
                (requirement_id,),
            ).fetchall()
        return [E2eWaiverRecord.model_validate_json(row[0]) for row in rows]

    def revoke_e2e_waiver(
        self, requirement_id: str, waiver_id: str, revoked_at: datetime
    ) -> E2eWaiverRecord:
        with self.connect(write=True) as conn:
            row = conn.execute(
                "SELECT payload FROM e2e_waivers WHERE requirement_id = ? AND waiver_id = ?",
                (requirement_id, waiver_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"E2E waiver not found: {waiver_id}")
            waiver = E2eWaiverRecord.model_validate_json(row[0])
            updated = waiver.model_copy(update={"revoked_at": revoked_at})
            conn.execute(
                "UPDATE e2e_waivers SET payload = ? WHERE waiver_id = ?",
                (updated.model_dump_json(), waiver_id),
            )
        return updated
