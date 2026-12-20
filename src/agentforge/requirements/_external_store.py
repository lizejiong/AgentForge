"""Hub persistence for publication delivery, production plans and shared test leases."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from agentforge.config.external import ProjectExternalGovernanceConfig

PUBLICATION_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS external_publications (
        pub_id TEXT PRIMARY KEY, lineage_id TEXT NOT NULL, requirement_id TEXT NOT NULL,
        revision INTEGER NOT NULL, destination_id TEXT NOT NULL, provider_id TEXT NOT NULL,
        artifact_type TEXT NOT NULL, artifact_key TEXT NOT NULL, pub_version INTEGER NOT NULL,
        milestone TEXT NOT NULL, content_hash TEXT NOT NULL, published_hash TEXT,
        data_classification TEXT NOT NULL, acl_scope TEXT NOT NULL, payload_markdown TEXT NOT NULL,
        status TEXT NOT NULL, external_id TEXT, external_url TEXT, lease_owner TEXT,
        lease_expires_at REAL, retry_count INTEGER NOT NULL DEFAULT 0, next_retry_at REAL,
        last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        target_digest TEXT NOT NULL, UNIQUE(artifact_key, pub_version)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_ext_pub_pending ON external_publications(status, next_retry_at)""",
    """CREATE INDEX IF NOT EXISTS idx_ext_pub_req ON external_publications(requirement_id, artifact_key)""",
)

PRODUCTION_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS external_prod_changes (
        prod_change_id TEXT PRIMARY KEY, requirement_id TEXT NOT NULL, lineage_id TEXT NOT NULL,
        revision INTEGER NOT NULL, resource_id TEXT NOT NULL, physical_target_key TEXT NOT NULL,
        provider_id TEXT NOT NULL, manifest_digest TEXT NOT NULL, qualification_snapshot_json TEXT NOT NULL,
        provider_plan_id TEXT NOT NULL, plan_hash TEXT NOT NULL, expected_version TEXT NOT NULL,
        diff_json TEXT NOT NULL, pending_apply_id TEXT, idempotency_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL, ticket_id TEXT, ticket_url TEXT, ticket_state TEXT, ticket_status TEXT,
        approved_by TEXT, approved_at TEXT, approval_digest TEXT NOT NULL, revise_disposition TEXT,
        last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_ext_prod_req ON external_prod_changes(requirement_id, resource_id)""",
    """CREATE INDEX IF NOT EXISTS idx_ext_prod_lineage ON external_prod_changes(lineage_id, revision)""",
)


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


@contextmanager
def external_connection(db_path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(db_path, timeout=10)) as conn, conn:
        conn.row_factory = sqlite3.Row
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn


def current_project_governance(hub_root: Path, requirement_id: str) -> ProjectExternalGovernanceConfig:
    path = hub_root / "requirements.db"
    if not path.is_file():
        raise ValueError("Requirement external resource policy is unavailable")
    with closing(sqlite3.connect(path, timeout=15)) as conn:
        row = conn.execute(
            """SELECT p.payload FROM requirements r JOIN business_projects p
               ON p.id=json_extract(r.payload, '$.project_id') WHERE r.id=?""",
            (requirement_id,),
        ).fetchone()
    if row is None:
        raise ValueError("Requirement external resource policy is unavailable")
    return ProjectExternalGovernanceConfig.model_validate(json.loads(row[0]).get("external_resources", {}))
