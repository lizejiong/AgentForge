"""Milestone outbox with ACL validation, durable delivery leases and monotonic versions."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from agentforge.config.external import ProjectExternalResource
from agentforge.config.loader import load_global_agent_config, resolve_org_config_path
from agentforge.config.secrets import reject_url_credentials
from agentforge.contracts.external import external_digest
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.store import EventLog, new_id, utc_now_iso
from agentforge.mcp_runtime.client import McpClient
from agentforge.mcp_runtime.protocol import McpOperationError
from agentforge.requirements._external_store import (
    PUBLICATION_SCHEMA,
    external_connection,
    table_exists,
)
from agentforge.requirements.models import BusinessProject, RequirementRecord

Milestone = Literal["on_spec_frozen", "on_delivery_accepted"]
_CLASSIFICATION = {"public": 0, "internal": 1, "restricted": 2}
_MAX_ATTEMPTS = 5


def safe_external_link(url: str) -> str:
    try:
        parsed = urlsplit(reject_url_credentials(url))
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            return parsed.geturl()
    except ValueError:
        pass
    raise ValueError("Provider returned an unsafe external link")


def _summary(
    record: RequirementRecord, resource: ProjectExternalResource, milestone: Milestone,
    tickets: list[dict], external_changes: list[str],
) -> str:
    policy = resource.publication
    plan = record.plan
    lines = [
        f"# {record.title}", "", f"{record.requirement_id} / v{record.version}", "",
        "## 目标", "", plan.goal, "", "## 需求", "",
        *(f"- {item.id} {item.title}" for item in plan.requirements), "", "## 验收范围", "",
        *(f"- {item.id} {item.description}" for item in plan.acceptance),
    ]
    if milestone == "on_delivery_accepted":
        lines.extend(["", "## 验收结论", "", "已验收"])
        lines.extend(
            f"- {repo_id} {delivery.pr_url}"
            for repo_id, delivery in sorted(record.deliveries.items()) if delivery.pr_url
        )
        lines.extend(f"- {ticket['ticket_id']} {ticket['ticket_url']}" for ticket in tickets)
        if policy.allow_external_change_details and external_changes:
            lines.extend(["", "## 外部变更", "", *external_changes])
    if policy.allow_full_td and record.td_markdown:
        lines.extend(["", "## 技术设计", "", record.td_markdown])
    return redact_text("\n".join(lines))[:120_000]


def enqueue_publications(
    conn: sqlite3.Connection,
    record: RequirementRecord,
    project: BusinessProject,
    milestone: Milestone,
    *,
    tickets: list[dict] | None = None,
    external_changes: list[str] | None = None,
) -> None:
    if record.entry_mode != "standard" or not record.approved_at or not record.plan:
        return
    destinations = [
        resource for resource in project.external_resources.resources.values()
        if resource.publication and resource.publication.enabled and (
            (milestone == "on_spec_frozen" and resource.category != "rag"
             and resource.publication.allow_on_spec_frozen)
            or (milestone == "on_delivery_accepted" and resource.publication.allow_on_delivery_accepted)
        )
    ]
    if not destinations:
        return
    for statement in PUBLICATION_SCHEMA:
        conn.execute(statement)
    lineage = record.lineage_id or record.requirement_id
    now = utc_now_iso()
    source_acls = {resource.publication.destination_acl for resource in destinations if resource.category != "rag"}
    # Approval freezes the exact authorized content. The delivery worker can only send that payload.
    for resource in destinations:
        policy = resource.publication
        allowed = bool(policy.destination_acl.strip()) and (
            _CLASSIFICATION[policy.data_classification] >= _CLASSIFICATION[record.data_classification]
        ) and (
            resource.category != "rag" or not source_acls or source_acls == {policy.destination_acl}
        )
        content = (
            _summary(record, resource, milestone, tickets or [], external_changes or [])
            if allowed else ""
        )
        kind = "rag_index" if resource.category == "rag" else "prd_summary"
        artifact_key = f"{lineage}:{resource.resource_id}:{kind}"
        target_digest = external_digest(resource.model_dump(mode="json"))
        content_hash = external_digest([content, record.data_classification, policy.destination_acl, target_digest])
        previous = conn.execute(
            """SELECT pub_version, revision, content_hash, milestone FROM external_publications
               WHERE artifact_key=? ORDER BY pub_version DESC LIMIT 1""",
            (artifact_key,),
        ).fetchone()
        if previous and (
            previous[1] > record.version
            or (previous[1] == record.version and previous[3] == "on_delivery_accepted"
                and milestone == "on_spec_frozen")
            or previous[2] == content_hash
        ):
            continue
        conn.execute(
            """INSERT INTO external_publications (
                pub_id, lineage_id, requirement_id, revision, destination_id, provider_id, artifact_type,
                artifact_key, pub_version, milestone, content_hash, data_classification, acl_scope,
                payload_markdown, status, last_error, created_at, updated_at, target_digest
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                new_id("pub"), lineage, record.requirement_id, record.version, resource.resource_id,
                resource.provider_id, kind, artifact_key, (previous[0] if previous else 0) + 1,
                milestone, content_hash, record.data_classification, policy.destination_acl,
                content, "PENDING" if allowed else "BLOCKED_POLICY",
                None if allowed else "Publication classification or ACL policy does not match",
                now, now, target_digest,
            ),
        )


class ArtifactPublisher:
    def __init__(self, store) -> None:
        self.store = store
        self.db_path: Path = store.db_path

    def rows(self, requirement_id: str) -> list[dict]:
        with external_connection(self.db_path) as conn:
            if not table_exists(conn, "external_publications"):
                return []
            return [dict(row) for row in conn.execute(
                "SELECT * FROM external_publications WHERE requirement_id=? ORDER BY pub_version DESC",
                (requirement_id,),
            )]

    def retry(self, requirement_id: str, pub_id: str | None = None) -> None:
        with external_connection(self.db_path, write=True) as conn:
            if table_exists(conn, "external_publications"):
                conn.execute(
                    """UPDATE external_publications SET status='PENDING', retry_count=0, next_retry_at=NULL
                       WHERE requirement_id=? AND (? IS NULL OR pub_id=?) AND (status='FAILED'
                       OR (status='BLOCKED_POLICY' AND payload_markdown != ''))""",
                    (requirement_id, pub_id, pub_id),
                )

    def _claim(self, requirement_id: str | None) -> dict | None:
        now = time.time()
        with external_connection(self.db_path, write=True) as conn:
            if not table_exists(conn, "external_publications"):
                return None
            conn.execute(
                """UPDATE external_publications AS p SET status='SUPERSEDED', lease_owner=NULL, lease_expires_at=NULL
                   WHERE (p.status IN ('PENDING','FAILED','BLOCKED_POLICY')
                          OR (p.status='PUBLISHING' AND p.lease_expires_at<=?))
                   AND EXISTS (SELECT 1 FROM external_publications n WHERE n.artifact_key=p.artifact_key
                               AND n.pub_version>p.pub_version)""",
                (now,),
            )
            row = conn.execute(
                """SELECT p.* FROM external_publications p
                   WHERE (? IS NULL OR p.requirement_id=?) AND
                     (p.status='PENDING' OR (p.status='FAILED' AND p.retry_count<? AND p.next_retry_at<=?)
                      OR (p.status='PUBLISHING' AND p.lease_expires_at<=?))
                   AND NOT EXISTS (SELECT 1 FROM external_publications old
                       WHERE old.artifact_key=p.artifact_key AND old.status='PUBLISHING' AND old.lease_expires_at>?)
                   ORDER BY p.created_at, p.pub_version LIMIT 1""",
                (requirement_id, requirement_id, _MAX_ATTEMPTS, now, now, now),
            ).fetchone()
            if row is None:
                return None
            owner = new_id("worker")
            conn.execute(
                """UPDATE external_publications SET status='PUBLISHING', lease_owner=?, lease_expires_at=?,
                   updated_at=? WHERE pub_id=?""",
                (owner, now + 720, utc_now_iso(), row["pub_id"]),
            )
            identity = conn.execute(
                """SELECT external_id FROM external_publications WHERE artifact_key=? AND external_id IS NOT NULL
                   ORDER BY pub_version DESC LIMIT 1""", (row["artifact_key"],),
            ).fetchone()
            return {**dict(row), "lease_owner": owner, "external_id": identity[0] if identity else None}

    def _finish(self, row: dict, status: str, *, result: dict | None = None, error: str | None = None) -> None:
        result = result or {}
        retries = row["retry_count"] + (status == "FAILED")
        with external_connection(self.db_path, write=True) as conn:
            changed = conn.execute(
                """UPDATE external_publications SET status=?, external_id=?, external_url=?, published_hash=?,
                   last_error=?, retry_count=?, next_retry_at=?, lease_owner=NULL, lease_expires_at=NULL, updated_at=?
                   WHERE pub_id=? AND lease_owner=?""",
                (
                    status, result.get("external_id"), result.get("external_url"),
                    row["content_hash"] if status == "PUBLISHED" else None, error, retries,
                    time.time() + 2 ** retries if status == "FAILED" else None,
                    utc_now_iso(), row["pub_id"], row["lease_owner"],
                ),
            ).rowcount
        if changed:
            req = row["requirement_id"]
            EventLog(self.store.root / "requirements" / req / "events.jsonl", run_id=req).append(
                "external.publication_updated", payload={
                    "pub_id": row["pub_id"], "destination_id": row["destination_id"],
                    "pub_version": row["pub_version"], "status": status,
                    "external_url": result.get("external_url"), "error": error,
                },
            )

    async def _send(self, row: dict) -> dict:
        record = self.store.get(row["requirement_id"])
        project = self.store.get_project(record.project_id)
        resource = project.external_resources.resources.get(row["destination_id"])
        if not resource or not resource.publication or not resource.publication.enabled or (
            external_digest(resource.model_dump(mode="json")) != row["target_digest"]
        ):
            raise McpOperationError("ERR_ACL_DENIED", "Publication authorization changed")
        config = load_global_agent_config()
        project.external_resources.validate_bindings(config.mcps)
        path = resolve_org_config_path()
        client = McpClient(config.mcps, cwd=path.parent if path else None)
        environment = "prod" if resource.prod else "test"
        live = await client.call(resource, "af_inspect", {}, scope="publish", environment=environment)
        policy = live["state_summary"]
        ceiling = policy.get("max_data_classification")
        if policy.get("acl_scope") != row["acl_scope"] or not isinstance(ceiling, str) or (
            _CLASSIFICATION.get(ceiling, -1) < _CLASSIFICATION[row["data_classification"]]
        ):
            raise McpOperationError("ERR_ACL_DENIED", "Destination ACL or classification does not match")
        result = await client.call(
            resource, "af_publish", {
                "artifact_key": row["artifact_key"], "title": redact_text(record.title),
                "markdown_content": row["payload_markdown"],
                "expected_pub_version": row["pub_version"], "existing_external_id": row["external_id"],
                "data_classification": row["data_classification"], "acl_scope": row["acl_scope"],
                "metadata": {
                    "requirement_id": row["requirement_id"], "lineage_id": row["lineage_id"],
                    "revision": row["revision"], "milestone": row["milestone"],
                    "content_hash": row["content_hash"],
                },
            }, scope="publish", environment=environment,
        )
        if result["pub_version"] != row["pub_version"]:
            raise McpOperationError("ERR_VERSION_CONFLICT", "Destination returned a different publication version")
        result["external_url"] = safe_external_link(result["external_url"])
        return result

    async def deliver_one(self, requirement_id: str | None = None) -> bool:
        row = self._claim(requirement_id)
        if row is None:
            return False
        try:
            result = await self._send(row)
        except asyncio.CancelledError:
            # The remote CAS key remains valid even when the request reached the provider.
            self._finish(row, "PENDING")
            raise
        except (McpOperationError, ValueError, KeyError, OSError) as exc:
            status = "BLOCKED_POLICY" if getattr(exc, "code", None) == "ERR_ACL_DENIED" else "FAILED"
            self._finish(row, status, error=str(exc) if isinstance(exc, McpOperationError) else "Publication configuration is invalid")
        else:
            self._finish(row, "PUBLISHED", result=result)
        return True

    async def flush_for_requirement(self, requirement_id: str, timeout_sec: float = 15) -> None:
        try:
            async with asyncio.timeout(timeout_sec):
                while await self.deliver_one(requirement_id):
                    pass
        except TimeoutError:
            return
