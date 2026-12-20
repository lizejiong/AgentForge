"""Durable Run-side plan and external execution journal in the existing SQLite database."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from agentforge.kernel.store import utc_now_iso

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS external_change_plans (
        plan_record_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, cycle INTEGER NOT NULL,
        requirement_revision INTEGER NOT NULL, candidate_head_sha TEXT NOT NULL,
        manifest_digest TEXT NOT NULL, payload_digests_json TEXT NOT NULL, binding_digest TEXT NOT NULL,
        resource_id TEXT NOT NULL, physical_target_key TEXT NOT NULL, provider_id TEXT NOT NULL,
        provider_plan_id TEXT NOT NULL, plan_hash TEXT NOT NULL, expected_version TEXT NOT NULL,
        risk_level TEXT NOT NULL, reversible INTEGER NOT NULL, snapshot_ref TEXT, static_checks_json TEXT NOT NULL,
        diff_json TEXT NOT NULL, approval_status TEXT NOT NULL, approved_by TEXT, approved_at TEXT,
        approval_digest TEXT NOT NULL, reject_reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_ext_plans_run_cycle
       ON external_change_plans(run_id, cycle, resource_id)""",
    """CREATE TABLE IF NOT EXISTS external_applied_changes (
        apply_record_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, cycle INTEGER NOT NULL,
        plan_record_id TEXT NOT NULL, resource_id TEXT NOT NULL, physical_target_key TEXT NOT NULL,
        manifest_digest TEXT NOT NULL, pending_apply_id TEXT, idempotency_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL, expected_version TEXT NOT NULL, after_version TEXT,
        reversible INTEGER NOT NULL, snapshot_id TEXT, receipt_json TEXT NOT NULL DEFAULT '{}',
        rollback_idempotency_key TEXT, rolled_back_at TEXT, last_error TEXT, created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_ext_applied_run ON external_applied_changes(run_id, status)""",
)


class ExternalStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db_path, timeout=15)) as conn, conn:
            conn.row_factory = sqlite3.Row
            if write:
                conn.execute("BEGIN IMMEDIATE")
                for statement in _SCHEMA:
                    conn.execute(statement)
            yield conn

    def _rows(self, table: str, run_id: str) -> list[dict]:
        if not self.db_path.is_file():
            return []
        with self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,),
            ).fetchone()
            if not exists:
                return []
            return [dict(row) for row in conn.execute(
                f"SELECT * FROM {table} WHERE run_id=? ORDER BY rowid", (run_id,)
            )]

    def plans(self, run_id: str) -> list[dict]:
        return self._rows("external_change_plans", run_id)

    def executions(self, run_id: str) -> list[dict]:
        return self._rows("external_applied_changes", run_id)

    def save_plans(self, run_id: str, rows: list[dict]) -> None:
        with self._connect(write=True) as conn:
            conn.execute(
                """UPDATE external_change_plans SET approval_status='SUPERSEDED', updated_at=?
                   WHERE run_id=? AND approval_status IN ('PENDING','APPROVED','AUTO_APPROVED','BLOCKED')""",
                (utc_now_iso(), run_id),
            )
            for row in rows:
                self._insert(conn, "external_change_plans", row)

    @staticmethod
    def _insert(conn: sqlite3.Connection, table: str, row: dict) -> None:
        names = ",".join(row)
        placeholders = ",".join("?" for _ in row)
        conn.execute(f"INSERT INTO {table} ({names}) VALUES ({placeholders})", tuple(row.values()))

    def decide(self, plan_ids: list[str], status: str, *, actor: str, reason: str | None = None) -> None:
        with self._connect(write=True) as conn:
            conn.executemany(
                """UPDATE external_change_plans SET approval_status=?, approved_by=?, approved_at=?,
                   reject_reason=?, updated_at=? WHERE plan_record_id=? AND approval_status='PENDING'""",
                [(status, actor, utc_now_iso(), reason, utc_now_iso(), key) for key in plan_ids],
            )

    def reserve(self, plan: dict, key: str) -> None:
        now = utc_now_iso()
        with self._connect(write=True) as conn:
            existing = conn.execute(
                "SELECT status FROM external_applied_changes WHERE idempotency_key=?", (key,),
            ).fetchone()
            if existing is not None:
                if existing["status"] != "FAILED_NOT_APPLIED":
                    raise ValueError("External execution already exists. Reconcile before retrying.")
                conn.execute(
                    """UPDATE external_applied_changes SET pending_apply_id=?, status='APPLYING', updated_at=?
                       WHERE idempotency_key=?""", (key, now, key),
                )
                return
            row = {
                column: plan[column] for column in (
                    "run_id", "cycle", "plan_record_id", "manifest_digest", "resource_id",
                    "physical_target_key", "expected_version", "reversible",
                )
            }
            self._insert(conn, "external_applied_changes", {
                **row, "apply_record_id": key, "idempotency_key": key, "pending_apply_id": key,
                "status": "APPLYING", "snapshot_id": plan["snapshot_ref"], "created_at": now, "updated_at": now,
            })

    def applied(self, key: str, receipt: dict) -> None:
        with self._connect(write=True) as conn:
            conn.execute(
                """UPDATE external_applied_changes SET status='APPLIED', pending_apply_id=NULL, after_version=?,
                   snapshot_id=COALESCE(?,snapshot_id), receipt_json=?, last_error=NULL, updated_at=?
                   WHERE idempotency_key=? AND pending_apply_id=?""",
                (receipt["after_version"], receipt.get("snapshot_id"), json.dumps(receipt), utc_now_iso(), key, key),
            )

    def apply_state(
        self, key: str, status: str, *, clear_pending: bool = False,
        error: str | None = None, observed_version: str | None = None,
    ) -> None:
        with self._connect(write=True) as conn:
            conn.execute(
                """UPDATE external_applied_changes SET status=?, pending_apply_id=CASE WHEN ? THEN NULL
                   ELSE pending_apply_id END, last_error=?, after_version=COALESCE(?,after_version),
                   updated_at=? WHERE idempotency_key=?""",
                (status, clear_pending, error, observed_version, utc_now_iso(), key),
            )

    def rollback_state(
        self, key: str, status: str, *, rollback_key: str | None = None, error: str | None = None,
    ) -> None:
        with self._connect(write=True) as conn:
            now = utc_now_iso()
            conn.execute(
                """UPDATE external_applied_changes SET status=?, rollback_idempotency_key=COALESCE(?,rollback_idempotency_key),
                   last_error=?, rolled_back_at=?, updated_at=? WHERE idempotency_key=?""",
                (status, rollback_key, error, now if status == "ROLLBACK_DONE" else None, now, key),
            )
