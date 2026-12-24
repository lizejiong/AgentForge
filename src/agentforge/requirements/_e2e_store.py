"""SQLite persistence mixin for requirement-scoped E2E runs and waivers."""

from __future__ import annotations

import sqlite3
from datetime import datetime

from agentforge.e2e.acceptance import find_active_waiver
from agentforge.e2e.models import (
    E2eCaseResult,
    E2eRunDetail,
    E2eRunSummary,
    E2eWaiverRecord,
)
from agentforge.e2e.snapshot import compute_snapshot_digest


class RequirementE2eStoreMixin:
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

    def claim_e2e_run_feedback(
        self, requirement_id: str, e2e_run_id: str, feedback_id: str
    ) -> tuple[E2eRunSummary, bool]:
        """Atomically claim feedback_id on an E2E run before triage; returns (summary, claimed)."""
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
            if summary.feedback_id:
                return summary, False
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
        return updated, True

    def release_e2e_run_feedback(
        self, requirement_id: str, e2e_run_id: str, feedback_id: str
    ) -> None:
        """Release a previously claimed feedback_id if feedback creation aborted before persisting."""
        clean_fb = feedback_id.strip()
        with self.connect(write=True) as conn:
            row = conn.execute(
                "SELECT summary_json, detail_json FROM e2e_runs WHERE requirement_id = ? AND e2e_run_id = ?",
                (requirement_id, e2e_run_id),
            ).fetchone()
            if row is None:
                return
            summary = E2eRunSummary.model_validate_json(row[0])
            if summary.feedback_id != clean_fb:
                return
            updated = summary.model_copy(update={"feedback_id": None})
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
        """Return unfinished runs and terminal cleanup-pending rows for lease-safe recovery."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT summary_json FROM e2e_runs
                WHERE json_extract(summary_json, '$.status') IN ('queued', 'running')
                   OR json_extract(summary_json, '$.cleanup_pending') = 1
                ORDER BY requirement_id ASC, sequence ASC
                """
            ).fetchall()
        return [E2eRunSummary.model_validate_json(row[0]) for row in rows]

    def reconcile_e2e_cleanup(self, requirement_id: str, e2e_run_id: str) -> None:
        """Clear a proven cleanup flag without changing terminal verification evidence."""
        with self.connect(write=True) as conn:
            row = conn.execute(
                "SELECT summary_json, detail_json FROM e2e_runs WHERE requirement_id=? AND e2e_run_id=?",
                (requirement_id, e2e_run_id),
            ).fetchone()
            if row is None:
                raise KeyError(e2e_run_id)
            summary = E2eRunSummary.model_validate_json(row[0])
            if summary.status in {"queued", "running"} or not summary.cleanup_pending:
                return
            summary = summary.model_copy(update={"cleanup_pending": False})
            detail = E2eRunDetail.model_validate_json(row[1]).model_copy(update={"summary": summary}) if row[1] else None
            conn.execute(
                "UPDATE e2e_runs SET summary_json=?, detail_json=? WHERE requirement_id=? AND e2e_run_id=?",
                (summary.model_dump_json(), detail.model_dump_json() if detail else None, requirement_id, e2e_run_id),
            )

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
