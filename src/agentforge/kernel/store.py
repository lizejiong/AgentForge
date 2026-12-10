"""StateStore abstraction, SQLite WAL implementation, and redacted events.jsonl bus."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import threading
import uuid
from abc import ABC, abstractmethod
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from pydantic import BaseModel, Field

from agentforge.kernel.redactor import redact_obj


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class ProjectRecord(BaseModel):
    project_id: str
    name: str
    local_root_path: str
    created_at: str


class RunRecord(BaseModel):
    run_id: str
    project_id: str
    run_slug: str
    entry_mode: str  # standard | lite | manual | design | verify
    hitl_mode: str   # standard | auto
    status: str      # INIT | RUNNING | PAUSED_HITL | ESCALATED | CANCELING | CANCEL_PENDING_CLEANUP | CANCELED | COMPLETED | FAILED
    pause_reason: str | None = None
    pause_context: dict[str, Any] = Field(default_factory=dict)
    current_cycle: int = 1
    current_stage: str = "init"
    current_step: str = "init"
    orig_branch: str
    base_commit_sha: str
    integration_branch: str
    submitted_commit_sha: str | None = None
    verified_commit_sha: str | None = None
    paused_head_sha: str | None = None
    cross_stage_rollbacks: int = 0
    cancel_requested_at: str | None = None
    created_at: str
    updated_at: str


class StepStateRecord(BaseModel):
    run_id: str
    cycle: int = 1
    step_key: str
    stage: str
    status: str  # PENDING | RUNNING | MERGING | PENDING_REVERIFY | COMPLETED | FAILED | CANCELED
    attempt: int = 0
    session_id: str | None = None
    session_fingerprint: str | None = None
    pending_merge_id: str | None = None
    commit_sha: str | None = None
    last_error_sig: str | None = None
    same_error_count: int = 0
    updated_at: str


class ActivePgidEntry(BaseModel):
    pgid: int
    pid: int
    start_time: str
    worktree_path: str | None = None


class RunLockRecord(BaseModel):
    run_id: str
    owner_pid: int
    owner_start_time: str
    surface: str
    active_pgids: list[ActivePgidEntry] = Field(default_factory=list)
    acquired_at: str
    heartbeat_at: str


class EventEntry(BaseModel):
    seq: int
    ts: str
    run_id: str
    event_type: str
    step_key: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class EventLog:
    """Append-only, redacted events.jsonl bus with monotonic seq per run."""

    def __init__(self, path: Path, run_id: str) -> None:
        self.path = path
        self.run_id = run_id
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _current_max_seq(self) -> int:
        if not self.path.is_file():
            return 0
        last_seq = 0
        with self.path.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    seq = int(data.get("seq", 0))
                    if seq > last_seq:
                        last_seq = seq
                except (ValueError, TypeError):
                    continue
        return last_seq

    def append(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        step_key: str | None = None,
    ) -> EventEntry:
        with self._lock:
            fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            try:
                # CLI and Web writers must allocate the sequence under the same lock.
                fcntl.flock(fd, fcntl.LOCK_EX)
                entry = EventEntry(
                    seq=self._current_max_seq() + 1,
                    ts=utc_now_iso(),
                    run_id=self.run_id,
                    event_type=event_type,
                    step_key=step_key,
                    payload=redact_obj(payload or {}),
                )
                line = entry.model_dump_json() + "\n"
                os.write(fd, line.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            return entry

    def read_since(self, after_seq: int = 0) -> list[EventEntry]:
        if not self.path.is_file():
            return []
        entries: list[EventEntry] = []
        with self.path.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = EventEntry.model_validate_json(line)
                except Exception:
                    continue
                if entry.seq > after_seq:
                    entries.append(entry)
        return entries


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    project_id          TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    local_root_path     TEXT NOT NULL,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id                TEXT PRIMARY KEY,
    project_id            TEXT NOT NULL,
    run_slug              TEXT UNIQUE NOT NULL,
    entry_mode            TEXT NOT NULL,
    hitl_mode             TEXT NOT NULL,
    status                TEXT NOT NULL,
    pause_reason          TEXT,
    pause_context_json    TEXT,
    current_cycle         INTEGER NOT NULL DEFAULT 1,
    current_stage         TEXT NOT NULL,
    current_step          TEXT NOT NULL,
    orig_branch           TEXT NOT NULL,
    base_commit_sha       TEXT NOT NULL,
    integration_branch    TEXT NOT NULL,
    submitted_commit_sha  TEXT,
    verified_commit_sha   TEXT,
    paused_head_sha       TEXT,
    cross_stage_rollbacks INTEGER NOT NULL DEFAULT 0,
    cancel_requested_at   TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS step_states (
    run_id              TEXT NOT NULL,
    cycle               INTEGER NOT NULL DEFAULT 1,
    step_key            TEXT NOT NULL,
    stage               TEXT NOT NULL,
    status              TEXT NOT NULL,
    attempt             INTEGER NOT NULL DEFAULT 0,
    session_id          TEXT,
    session_fingerprint TEXT,
    pending_merge_id    TEXT,
    commit_sha          TEXT,
    last_error_sig      TEXT,
    same_error_count    INTEGER NOT NULL DEFAULT 0,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (run_id, cycle, step_key)
);

CREATE TABLE IF NOT EXISTS invocations (
    invocation_id        TEXT PRIMARY KEY,
    run_id               TEXT NOT NULL,
    cycle                INTEGER NOT NULL,
    step_key             TEXT NOT NULL,
    task_id              TEXT,
    role_name            TEXT NOT NULL,
    prompt_id            TEXT,
    attempt              INTEGER NOT NULL DEFAULT 1,
    trigger_reason       TEXT NOT NULL DEFAULT 'initial',
    cli_name             TEXT NOT NULL,
    cli_version          TEXT NOT NULL,
    model                TEXT,
    reasoning_effort     TEXT,
    skills_json          TEXT NOT NULL DEFAULT '[]',
    mcps_json            TEXT NOT NULL DEFAULT '[]',
    mode                 TEXT NOT NULL,
    workspace_commit_sha TEXT NOT NULL,
    session_id           TEXT,
    session_resumed      INTEGER NOT NULL DEFAULT 0,
    exit_reason          TEXT NOT NULL,
    exit_code            INTEGER,
    artifact_paths_json  TEXT NOT NULL,
    duration_ms          INTEGER NOT NULL,
    input_tokens         INTEGER,
    output_tokens        INTEGER,
    cost_usd             REAL,
    raw_log_path         TEXT NOT NULL,
    error_summary        TEXT,
    created_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_locks (
    run_id              TEXT PRIMARY KEY,
    owner_pid           INTEGER NOT NULL,
    owner_start_time    TEXT NOT NULL,
    surface             TEXT NOT NULL,
    active_pgids_json   TEXT NOT NULL DEFAULT '[]',
    acquired_at         TEXT NOT NULL,
    heartbeat_at        TEXT NOT NULL
);
"""


class StateStore(ABC):
    """Abstract storage interface (SQLite in V1, replaceable with PostgreSQL in V3)."""

    @abstractmethod
    def upsert_project(self, project: ProjectRecord) -> None: ...

    @abstractmethod
    def get_project(self, project_id: str) -> ProjectRecord | None: ...

    @abstractmethod
    def list_projects(self) -> list[ProjectRecord]: ...

    @abstractmethod
    def create_run(self, run: RunRecord) -> None: ...

    @abstractmethod
    def get_run(self, run_id: str) -> RunRecord | None: ...

    @abstractmethod
    def get_run_by_slug(self, run_slug: str) -> RunRecord | None: ...

    @abstractmethod
    def list_runs(self, project_id: str | None = None) -> list[RunRecord]: ...

    @abstractmethod
    def update_run(self, run_id: str, **fields: Any) -> RunRecord: ...

    @abstractmethod
    def request_cancel(self, run_id: str) -> RunRecord: ...

    @abstractmethod
    def upsert_step(self, step: StepStateRecord) -> None: ...

    @abstractmethod
    def get_step(self, run_id: str, cycle: int, step_key: str) -> StepStateRecord | None: ...

    @abstractmethod
    def list_steps(self, run_id: str, cycle: int | None = None) -> list[StepStateRecord]: ...

    @abstractmethod
    def record_invocation(self, inv: dict[str, Any]) -> None: ...

    @abstractmethod
    def list_invocations(self, run_id: str) -> list[dict[str, Any]]: ...

    @abstractmethod
    def upsert_run_lock(self, lock: RunLockRecord) -> None: ...

    @abstractmethod
    def get_run_lock(self, run_id: str) -> RunLockRecord | None: ...

    @abstractmethod
    def update_run_lock_heartbeat(self, run_id: str, heartbeat_at: str) -> None: ...

    @abstractmethod
    def update_run_lock_pgids(self, run_id: str, active_pgids: list[ActivePgidEntry]) -> None: ...

    @abstractmethod
    def delete_run_lock(self, run_id: str) -> None: ...


class SqliteStateStore(StateStore):
    """SQLite WAL StateStore with BEGIN IMMEDIATE short write transactions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,  # explicit BEGIN IMMEDIATE control
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        with self._read_conn() as conn:
            conn.executescript(_SCHEMA_SQL)

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    # -- Projects --
    def upsert_project(self, project: ProjectRecord) -> None:
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO projects (project_id, name, local_root_path, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    name = excluded.name,
                    local_root_path = excluded.local_root_path
                """,
                (project.project_id, project.name, project.local_root_path, project.created_at),
            )

    def get_project(self, project_id: str) -> ProjectRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            return ProjectRecord(**dict(row)) if row else None

    def list_projects(self) -> list[ProjectRecord]:
        with self._read_conn() as conn:
            rows = conn.execute("SELECT * FROM projects ORDER BY created_at DESC").fetchall()
            return [ProjectRecord(**dict(r)) for r in rows]

    # -- Runs --
    def _row_to_run(self, row: sqlite3.Row) -> RunRecord:
        d = dict(row)
        raw_ctx = d.pop("pause_context_json", None)
        d["pause_context"] = json.loads(raw_ctx) if raw_ctx else {}
        return RunRecord(**d)

    def create_run(self, run: RunRecord) -> None:
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, project_id, run_slug, entry_mode, hitl_mode, status,
                    pause_reason, pause_context_json, current_cycle, current_stage,
                    current_step, orig_branch, base_commit_sha, integration_branch,
                    submitted_commit_sha, verified_commit_sha, paused_head_sha,
                    cross_stage_rollbacks, cancel_requested_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run.run_id,
                    run.project_id,
                    run.run_slug,
                    run.entry_mode,
                    run.hitl_mode,
                    run.status,
                    run.pause_reason,
                    json.dumps(run.pause_context, ensure_ascii=False),
                    run.current_cycle,
                    run.current_stage,
                    run.current_step,
                    run.orig_branch,
                    run.base_commit_sha,
                    run.integration_branch,
                    run.submitted_commit_sha,
                    run.verified_commit_sha,
                    run.paused_head_sha,
                    run.cross_stage_rollbacks,
                    run.cancel_requested_at,
                    run.created_at,
                    run.updated_at,
                ),
            )

    def get_run(self, run_id: str) -> RunRecord | None:
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return self._row_to_run(row) if row else None

    def get_run_by_slug(self, run_slug: str) -> RunRecord | None:
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_slug = ?", (run_slug,)).fetchone()
            return self._row_to_run(row) if row else None

    def list_runs(self, project_id: str | None = None) -> list[RunRecord]:
        with self._read_conn() as conn:
            if project_id:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE project_id = ? ORDER BY created_at DESC",
                    (project_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM runs ORDER BY created_at DESC").fetchall()
            return [self._row_to_run(r) for r in rows]

    def update_run(self, run_id: str, **fields: Any) -> RunRecord:
        allowed = {
            "status",
            "pause_reason",
            "pause_context",
            "current_cycle",
            "current_stage",
            "current_step",
            "submitted_commit_sha",
            "verified_commit_sha",
            "paused_head_sha",
            "cross_stage_rollbacks",
            "cancel_requested_at",
            "hitl_mode",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"Unsupported run field: {k}")
            if k == "pause_context":
                updates["pause_context_json"] = json.dumps(v or {}, ensure_ascii=False)
            else:
                updates[k] = v
        updates["updated_at"] = utc_now_iso()

        set_clause = ", ".join(f"{col} = ?" for col in updates)
        values = list(updates.values()) + [run_id]
        with self._write_tx() as conn:
            cur = conn.execute(f"UPDATE runs SET {set_clause} WHERE run_id = ?", values)
            if cur.rowcount == 0:
                raise KeyError(f"Run not found: {run_id}")
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return self._row_to_run(row)

    def request_cancel(self, run_id: str) -> RunRecord:
        """Cooperative cancel: write cancel_requested_at without acquiring run.lock."""
        now = utc_now_iso()
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE runs
                SET cancel_requested_at = COALESCE(cancel_requested_at, ?),
                    updated_at = ?
                WHERE run_id = ?
                """,
                (now, now, run_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Run not found: {run_id}")
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return self._row_to_run(row)

    # -- Steps --
    def upsert_step(self, step: StepStateRecord) -> None:
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO step_states (
                    run_id, cycle, step_key, stage, status, attempt, session_id, session_fingerprint,
                    pending_merge_id, commit_sha, last_error_sig, same_error_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, cycle, step_key) DO UPDATE SET
                    stage = excluded.stage,
                    status = excluded.status,
                    attempt = excluded.attempt,
                    session_id = excluded.session_id,
                    session_fingerprint = excluded.session_fingerprint,
                    pending_merge_id = excluded.pending_merge_id,
                    commit_sha = excluded.commit_sha,
                    last_error_sig = excluded.last_error_sig,
                    same_error_count = excluded.same_error_count,
                    updated_at = excluded.updated_at
                """,
                (
                    step.run_id,
                    step.cycle,
                    step.step_key,
                    step.stage,
                    step.status,
                    step.attempt,
                    step.session_id,
                    step.session_fingerprint,
                    step.pending_merge_id,
                    step.commit_sha,
                    step.last_error_sig,
                    step.same_error_count,
                    step.updated_at,
                ),
            )

    def get_step(self, run_id: str, cycle: int, step_key: str) -> StepStateRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM step_states WHERE run_id = ? AND cycle = ? AND step_key = ?",
                (run_id, cycle, step_key),
            ).fetchone()
            return StepStateRecord(**dict(row)) if row else None

    def list_steps(self, run_id: str, cycle: int | None = None) -> list[StepStateRecord]:
        with self._read_conn() as conn:
            if cycle is not None:
                rows = conn.execute(
                    "SELECT * FROM step_states WHERE run_id = ? AND cycle = ? ORDER BY updated_at ASC",
                    (run_id, cycle),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM step_states WHERE run_id = ? ORDER BY cycle ASC, updated_at ASC",
                    (run_id,),
                ).fetchall()
            return [StepStateRecord(**dict(r)) for r in rows]

    # -- Invocations --
    def record_invocation(self, inv: dict[str, Any]) -> None:
        usage = inv.get("usage") or {}
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO invocations (
                    invocation_id, run_id, cycle, step_key, task_id,
                    role_name, prompt_id, attempt, trigger_reason,
                    cli_name, cli_version, model, reasoning_effort,
                    skills_json, mcps_json,
                    mode, workspace_commit_sha, session_id, session_resumed, exit_reason,
                    exit_code, artifact_paths_json, duration_ms, input_tokens, output_tokens,
                    cost_usd, raw_log_path, error_summary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    inv["invocation_id"],
                    inv["run_id"],
                    inv["cycle"],
                    inv["step_key"],
                    inv.get("task_id"),
                    inv.get("role_name") or "coder",
                    inv.get("prompt_id"),
                    int(inv.get("attempt") or 1),
                    inv.get("trigger_reason") or "initial",
                    inv["cli_name"],
                    inv["cli_version"],
                    inv.get("model"),
                    inv.get("reasoning_effort"),
                    json.dumps(inv.get("skills_used") or [], ensure_ascii=False),
                    json.dumps(inv.get("mcps_used") or [], ensure_ascii=False),
                    inv["mode"],
                    inv["workspace_commit_sha"],
                    inv.get("session_id"),
                    1 if inv.get("session_resumed") else 0,
                    inv["exit_reason"],
                    inv.get("exit_code"),
                    json.dumps(inv.get("artifact_paths") or [], ensure_ascii=False),
                    inv["duration_ms"],
                    usage.get("input_tokens") if isinstance(usage, dict) else inv.get("input_tokens"),
                    usage.get("output_tokens") if isinstance(usage, dict) else inv.get("output_tokens"),
                    usage.get("cost_usd") if isinstance(usage, dict) else inv.get("cost_usd"),
                    inv["raw_log_path"],
                    inv.get("error_summary"),
                    inv.get("created_at") or utc_now_iso(),
                ),
            )

    def list_invocations(self, run_id: str) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM invocations WHERE run_id = ? ORDER BY created_at ASC",
                (run_id,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["artifact_paths"] = json.loads(d.pop("artifact_paths_json", "[]"))
                d["skills_used"] = json.loads(d.pop("skills_json", "[]"))
                d["mcps_used"] = json.loads(d.pop("mcps_json", "[]"))
                d["session_resumed"] = bool(d["session_resumed"])
                out.append(d)
            return out

    # -- Run Locks (observability & residual PGID registry) --
    def upsert_run_lock(self, lock: RunLockRecord) -> None:
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO run_locks (
                    run_id, owner_pid, owner_start_time, surface,
                    active_pgids_json, acquired_at, heartbeat_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    owner_pid = excluded.owner_pid,
                    owner_start_time = excluded.owner_start_time,
                    surface = excluded.surface,
                    active_pgids_json = excluded.active_pgids_json,
                    acquired_at = excluded.acquired_at,
                    heartbeat_at = excluded.heartbeat_at
                """,
                (
                    lock.run_id,
                    lock.owner_pid,
                    lock.owner_start_time,
                    lock.surface,
                    json.dumps([p.model_dump() for p in lock.active_pgids]),
                    lock.acquired_at,
                    lock.heartbeat_at,
                ),
            )

    def get_run_lock(self, run_id: str) -> RunLockRecord | None:
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM run_locks WHERE run_id = ?", (run_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            pgids_raw = json.loads(d.pop("active_pgids_json", "[]"))
            d["active_pgids"] = [ActivePgidEntry(**p) for p in pgids_raw]
            return RunLockRecord(**d)

    def update_run_lock_heartbeat(self, run_id: str, heartbeat_at: str) -> None:
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE run_locks SET heartbeat_at = ? WHERE run_id = ?",
                (heartbeat_at, run_id),
            )

    def update_run_lock_pgids(self, run_id: str, active_pgids: list[ActivePgidEntry]) -> None:
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE run_locks SET active_pgids_json = ? WHERE run_id = ?",
                (json.dumps([p.model_dump() for p in active_pgids]), run_id),
            )

    def delete_run_lock(self, run_id: str) -> None:
        with self._write_tx() as conn:
            conn.execute("DELETE FROM run_locks WHERE run_id = ?", (run_id,))
