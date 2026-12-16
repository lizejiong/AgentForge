"""Local SQLite storage for requirement records, business projects, and E2E acceptance evidence."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from agentforge.e2e.acceptance import find_active_waiver
from agentforge.e2e.models import (
    E2eCaseResult,
    E2eRunDetail,
    E2eRunSummary,
    E2eWaiverRecord,
)
from agentforge.e2e.snapshot import compute_snapshot_digest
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
            conn.execute("PRAGMA journal_mode=WAL")
        with self.connect(write=True) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS business_projects (id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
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

    def ingest_e2e_run(
        self,
        summary: E2eRunSummary,
        cases: list[E2eCaseResult],
    ) -> tuple[E2eRunSummary, bool]:
        """Atomically validate idempotency/conflict, assign monotonic sequence, and persist summary + detail."""
        with self.connect(write=True) as conn:
            self._load(conn, summary.requirement_id)
            existing_row = conn.execute(
                "SELECT summary_json, detail_json FROM e2e_runs WHERE requirement_id = ? AND e2e_run_id = ?",
                (summary.requirement_id, summary.e2e_run_id),
            ).fetchone()
            if existing_row is not None:
                existing_summary = E2eRunSummary.model_validate_json(existing_row[0])
                if (
                    summary.import_digest is not None
                    and existing_summary.import_digest == summary.import_digest
                ):
                    if summary.environment_confirmed and not existing_summary.environment_confirmed:
                        upgraded = existing_summary.model_copy(
                            update={"environment_confirmed": True}
                        )
                        new_detail_json = existing_row[1]
                        if new_detail_json is not None:
                            detail = E2eRunDetail.model_validate_json(new_detail_json)
                            new_detail_json = detail.model_copy(
                                update={"summary": upgraded}
                            ).model_dump_json()
                        conn.execute(
                            """
                            UPDATE e2e_runs
                            SET summary_json = ?, detail_json = ?
                            WHERE requirement_id = ? AND e2e_run_id = ?
                            """,
                            (
                                upgraded.model_dump_json(),
                                new_detail_json,
                                summary.requirement_id,
                                summary.e2e_run_id,
                            ),
                        )
                        return upgraded, False
                    return existing_summary, False
                raise ValueError(
                    f"E2E 运行 {summary.e2e_run_id} 在需求 {summary.requirement_id} 下已存在且内容不一致，拒绝覆盖。"
                )

            seq_row = conn.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM e2e_runs WHERE requirement_id = ?",
                (summary.requirement_id,),
            ).fetchone()
            next_seq = int(seq_row[0]) if seq_row else 1
            saved_summary = summary.model_copy(update={"sequence": next_seq})
            detail = E2eRunDetail(summary=saved_summary, cases=cases)
            conn.execute(
                """
                INSERT INTO e2e_runs (
                    requirement_id, e2e_run_id, sequence, summary_json, detail_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    saved_summary.requirement_id,
                    saved_summary.e2e_run_id,
                    saved_summary.sequence,
                    saved_summary.model_dump_json(),
                    detail.model_dump_json(),
                ),
            )
        return saved_summary, True

    def confirm_e2e_run_environment(
        self, requirement_id: str, e2e_run_id: str
    ) -> tuple[E2eRunSummary, bool]:
        """Explicitly confirm execution environment for an already-ingested E2E run."""
        with self.connect(write=True) as conn:
            self._load(conn, requirement_id)
            row = conn.execute(
                "SELECT summary_json, detail_json FROM e2e_runs WHERE requirement_id = ? AND e2e_run_id = ?",
                (requirement_id, e2e_run_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"E2E run not found: {e2e_run_id}")
            summary = E2eRunSummary.model_validate_json(row[0])
            if summary.origin == "imported" and not summary.import_digest:
                raise ValueError("未携带有效摘要的导入报告不支持直接确认环境，请重新导入完整报告。")
            if summary.environment_confirmed:
                return summary, False
            updated = summary.model_copy(update={"environment_confirmed": True})
            new_detail_json = row[1]
            if new_detail_json is not None:
                detail = E2eRunDetail.model_validate_json(new_detail_json)
                new_detail_json = detail.model_copy(
                    update={"summary": updated}
                ).model_dump_json()
            conn.execute(
                """
                UPDATE e2e_runs
                SET summary_json = ?, detail_json = ?
                WHERE requirement_id = ? AND e2e_run_id = ?
                """,
                (updated.model_dump_json(), new_detail_json, requirement_id, e2e_run_id),
            )
        return updated, True

    def link_e2e_run_feedback(
        self, requirement_id: str, e2e_run_id: str, feedback_id: str
    ) -> E2eRunSummary:
        """Bind an integration feedback_id onto an existing E2E run without altering terminal status."""
        clean_fb = feedback_id.strip()
        if not clean_fb:
            raise ValueError("feedback_id cannot be blank")
        with self.connect(write=True) as conn:
            self._load(conn, requirement_id)
            row = conn.execute(
                "SELECT summary_json, detail_json FROM e2e_runs WHERE requirement_id = ? AND e2e_run_id = ?",
                (requirement_id, e2e_run_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"E2E run not found: {e2e_run_id}")
            summary = E2eRunSummary.model_validate_json(row[0])
            updated = summary.model_copy(update={"feedback_id": clean_fb})
            new_detail_json = row[1]
            if new_detail_json is not None:
                detail = E2eRunDetail.model_validate_json(new_detail_json)
                new_detail_json = detail.model_copy(
                    update={"summary": updated}
                ).model_dump_json()
            conn.execute(
                """
                UPDATE e2e_runs
                SET summary_json = ?, detail_json = ?
                WHERE requirement_id = ? AND e2e_run_id = ?
                """,
                (updated.model_dump_json(), new_detail_json, requirement_id, e2e_run_id),
            )
        return updated

    def create_e2e_run(self, summary: E2eRunSummary) -> E2eRunSummary:
        """Create a brand-new non-terminal E2E run record; rejects duplicate (requirement_id, e2e_run_id)."""
        if summary.status not in {"queued", "running"}:
            raise ValueError(f"create_e2e_run requires non-terminal status, got {summary.status!r}")
        with self.connect(write=True) as conn:
            self._load(conn, summary.requirement_id)
            exists = conn.execute(
                "SELECT 1 FROM e2e_runs WHERE requirement_id = ? AND e2e_run_id = ?",
                (summary.requirement_id, summary.e2e_run_id),
            ).fetchone()
            if exists is not None:
                raise ValueError(
                    f"E2E 运行 {summary.e2e_run_id} 在需求 {summary.requirement_id} 下已存在，禁止重复创建或覆盖。"
                )
            row = conn.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM e2e_runs WHERE requirement_id = ?",
                (summary.requirement_id,),
            ).fetchone()
            next_seq = int(row[0]) if row else 1
            to_save = summary.model_copy(update={"sequence": next_seq})
            conn.execute(
                """
                INSERT INTO e2e_runs (
                    requirement_id, e2e_run_id, sequence, summary_json, detail_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    to_save.requirement_id,
                    to_save.e2e_run_id,
                    to_save.sequence,
                    to_save.model_dump_json(),
                    None,
                ),
            )
        return to_save

    def update_e2e_run_state(
        self,
        summary: E2eRunSummary,
        detail: E2eRunDetail | None = None,
    ) -> E2eRunSummary:
        """Update an existing non-terminal E2E run, preserving sequence and enforcing terminal immutability."""
        with self.connect(write=True) as conn:
            self._load(conn, summary.requirement_id)
            row = conn.execute(
                "SELECT summary_json FROM e2e_runs WHERE requirement_id = ? AND e2e_run_id = ?",
                (summary.requirement_id, summary.e2e_run_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"E2E run not found: {summary.e2e_run_id}")
            existing = E2eRunSummary.model_validate_json(row[0])
            if existing.status not in {"queued", "running"}:
                raise ValueError(
                    f"E2E 运行 {summary.e2e_run_id} 已处于终态 {existing.status!r}，禁止覆盖。"
                )
            to_save = summary.model_copy(update={"sequence": existing.sequence})
            if detail is not None:
                detail = detail.model_copy(update={"summary": to_save})
            detail_json = detail.model_dump_json() if detail is not None else None
            conn.execute(
                """
                UPDATE e2e_runs
                SET summary_json = ?, detail_json = COALESCE(?, detail_json)
                WHERE requirement_id = ? AND e2e_run_id = ?
                """,
                (
                    to_save.model_dump_json(),
                    detail_json,
                    to_save.requirement_id,
                    to_save.e2e_run_id,
                ),
            )
        return to_save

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
                INSERT INTO e2e_runs (requirement_id, e2e_run_id, sequence, summary_json, detail_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(requirement_id, e2e_run_id) DO UPDATE SET
                    sequence = excluded.sequence,
                    summary_json = excluded.summary_json,
                    detail_json = COALESCE(excluded.detail_json, e2e_runs.detail_json)
                """,
                (
                    to_save.requirement_id,
                    to_save.e2e_run_id,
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

    def list_incomplete_e2e_runs(self) -> list[E2eRunSummary]:
        """Return all queued or running E2E runs across requirements for lease-safe recovery."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT summary_json FROM e2e_runs
                WHERE json_extract(summary_json, '$.status') IN ('queued', 'running')
                ORDER BY requirement_id ASC, sequence ASC
                """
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

    def create_e2e_waiver(self, waiver: E2eWaiverRecord) -> E2eWaiverRecord:
        """Atomically check for an active waiver on the same snapshot and insert in one write transaction."""
        digest = compute_snapshot_digest(waiver.snapshot)
        with self.connect(write=True) as conn:
            self._load(conn, waiver.requirement_id)
            rows = conn.execute(
                "SELECT payload FROM e2e_waivers WHERE requirement_id = ? ORDER BY rowid ASC",
                (waiver.requirement_id,),
            ).fetchall()
            existing = find_active_waiver(
                [E2eWaiverRecord.model_validate_json(row[0]) for row in rows],
                waiver.snapshot,
            )
            if existing is not None:
                raise ValueError(
                    f"当前快照已存在有效豁免（{existing.waiver_id}），请先撤销后再新建。"
                )
            try:
                conn.execute(
                    """
                    INSERT INTO e2e_waivers (
                        waiver_id, requirement_id, snapshot_digest, is_active, payload
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        waiver.waiver_id,
                        waiver.requirement_id,
                        digest,
                        1 if waiver.is_active else 0,
                        waiver.model_dump_json(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("当前快照已存在有效豁免，请勿重复创建。") from exc
        return waiver

    def save_e2e_waiver(self, waiver: E2eWaiverRecord) -> E2eWaiverRecord:
        digest = compute_snapshot_digest(waiver.snapshot)
        with self.connect(write=True) as conn:
            self._load(conn, waiver.requirement_id)
            try:
                conn.execute(
                    """
                    INSERT INTO e2e_waivers (
                        waiver_id, requirement_id, snapshot_digest, is_active, payload
                    )
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(waiver_id) DO UPDATE SET
                        snapshot_digest = excluded.snapshot_digest,
                        is_active = excluded.is_active,
                        payload = excluded.payload
                    """,
                    (
                        waiver.waiver_id,
                        waiver.requirement_id,
                        digest,
                        1 if waiver.is_active else 0,
                        waiver.model_dump_json(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("当前快照已存在有效豁免，请勿重复创建。") from exc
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
                """
                UPDATE e2e_waivers
                SET is_active = 0, payload = ?
                WHERE requirement_id = ? AND waiver_id = ?
                """,
                (updated.model_dump_json(), requirement_id, waiver_id),
            )
        return updated
