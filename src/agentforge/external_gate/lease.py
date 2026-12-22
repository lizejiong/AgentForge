"""Shared test target leases, scoped to the requirement that owns the evidence window."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from agentforge.config.external import ProjectExternalResource
from agentforge.contracts.external import external_digest
from agentforge.kernel import file_lock
from agentforge.kernel.store import utc_now_iso
from agentforge.mcp_runtime.client import McpClient
from agentforge.mcp_runtime.protocol import McpOperationError

_SCHEMA = """CREATE TABLE IF NOT EXISTS external_test_leases (
    physical_target_key TEXT PRIMARY KEY, requirement_id TEXT NOT NULL, run_id TEXT,
    lease_token TEXT NOT NULL, provider_id TEXT NOT NULL, acquired_at TEXT NOT NULL, expires_at TEXT NOT NULL
)"""
_TTL = 3600


class ExternalTestLeases:
    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or Path(os.environ.get("AGENTFORGE_HUB", Path.home() / ".agentforge" / "hub"))).expanduser().resolve()
        self.db_path = self.root / "requirements.db"

    @contextmanager
    def _lock(self, key: str) -> Iterator[None]:
        directory = self.root / "external-leases"
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / external_digest(key)).open("ab") as handle:
            try:
                file_lock.acquire(handle.fileno())
            except BlockingIOError:
                raise McpOperationError("ERR_LEASE_CONFLICT", "The test target lease is being updated") from None
            yield

    def lookup(self, target: str) -> dict | None:
        if not self.db_path.is_file():
            return None
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='external_test_leases' AND type='table'"
            ).fetchone():
                return None
            row = conn.execute(
                "SELECT * FROM external_test_leases WHERE physical_target_key=?", (target,)
            ).fetchone()
        return dict(row) if row else None

    def claim_objects(self, owner: str, run_id: str, objects: set[tuple[str, str]]) -> None:
        if not objects or owner == run_id:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path, timeout=15)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS external_test_owners (
                    requirement_id TEXT NOT NULL, physical_target_key TEXT NOT NULL, target_object TEXT NOT NULL,
                    run_id TEXT NOT NULL, PRIMARY KEY(requirement_id, physical_target_key, target_object)
                )"""
            )
            for target, obj in sorted(objects):
                conn.execute(
                    "INSERT OR IGNORE INTO external_test_owners VALUES (?,?,?,?)",
                    (owner, target, obj, run_id),
                )
                assigned, = conn.execute(
                    """SELECT run_id FROM external_test_owners
                       WHERE requirement_id=? AND physical_target_key=? AND target_object=?""",
                    (owner, target, obj),
                ).fetchone()
                if assigned != run_id:
                    raise McpOperationError("ERR_STATIC_POLICY_BLOCKED", f"{target}/{obj} is owned by Run {assigned}")

    @staticmethod
    def _valid(row: dict | None, remaining: int = 0) -> bool:
        return bool(row and (datetime.fromisoformat(row["expires_at"]) - datetime.now(UTC)).total_seconds() > remaining)

    def check(self, resource: ProjectExternalResource, owner: str) -> bool:
        if resource.test is None or resource.test.isolation_mode != "shared_lease":
            return True
        row = self.lookup(resource.test.physical_target_key)
        return self._valid(row) and row["requirement_id"] == owner and row["provider_id"] == resource.provider_id

    async def acquire(
        self, client: McpClient, resource: ProjectExternalResource, owner: str, run_id: str,
        *, ephemeral: dict[str, str] | None = None,
    ) -> str | None:
        if resource.test is None or resource.test.isolation_mode != "shared_lease":
            return None
        key = resource.test.physical_target_key
        with self._lock(key):
            existing = self.lookup(key)
            if self._valid(existing):
                if existing["requirement_id"] != owner or existing["provider_id"] != resource.provider_id:
                    raise McpOperationError("ERR_LEASE_CONFLICT", "Test target is leased by another requirement")
                if self._valid(existing, remaining=120):
                    return existing["lease_token"]
            receipt = await client.call(
                resource, "af_acquire_lease", {"physical_target_key": key, "owner_id": owner, "ttl_sec": _TTL},
                scope="test_apply", ephemeral=ephemeral,
            )
            if not self._valid(receipt, remaining=120):
                raise McpOperationError("ERR_LEASE_CONFLICT", "Provider returned an insufficient lease window")
            with closing(sqlite3.connect(self.db_path, timeout=15)) as conn, conn:
                conn.execute(_SCHEMA)
                conn.execute(
                    """INSERT INTO external_test_leases VALUES (?,?,?,?,?,?,?)
                       ON CONFLICT(physical_target_key) DO UPDATE SET requirement_id=excluded.requirement_id,
                       run_id=excluded.run_id, lease_token=excluded.lease_token, provider_id=excluded.provider_id,
                       acquired_at=excluded.acquired_at, expires_at=excluded.expires_at""",
                    (key, owner, run_id, receipt["lease_token"], resource.provider_id, utc_now_iso(), receipt["expires_at"]),
                )
            return receipt["lease_token"]

    async def release(
        self, client: McpClient, resource: ProjectExternalResource, owner: str,
        *, ephemeral: dict[str, str] | None = None,
    ) -> None:
        if resource.test is None or resource.test.isolation_mode != "shared_lease":
            return
        key = resource.test.physical_target_key
        with self._lock(key):
            row = self.lookup(key)
            if row is None or row["requirement_id"] != owner or row["provider_id"] != resource.provider_id:
                return
            if self._valid(row):
                await client.call(
                    resource, "af_release_lease", {
                        "physical_target_key": key, "owner_id": owner, "ttl_sec": _TTL,
                        "lease_token": row["lease_token"],
                    }, scope="test_apply", ephemeral=ephemeral,
                )
            with closing(sqlite3.connect(self.db_path, timeout=15)) as conn, conn:
                conn.execute(
                    "DELETE FROM external_test_leases WHERE physical_target_key=? AND lease_token=?",
                    (key, row["lease_token"]),
                )
