"""Queue accepted delivery artifacts after required production ticket receipts."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import suppress

from agentforge.contracts.external import external_digest
from agentforge.requirements._external_prod import production_manifest, production_rows
from agentforge.requirements._publisher import ArtifactPublisher, enqueue_publications


class RequirementExternalDeliveryMixin:
    def _queue_delivery_publications(self, requirement_id: str) -> None:
        record = self.store.get(requirement_id)
        project = self.store.get_project(record.project_id)
        if not any(
            res.publication and res.publication.enabled
            for res in project.external_resources.resources.values()
        ) or record.entry_mode != "standard" or not record.plan:
            return
        status = self._status_for_record(record)
        writable = {item.repo_id for item in record.plan.repositories if item.role == "write"}
        if status.status != "accepted" or not writable or not writable <= record.deliveries.keys():
            return
        versions = {repo.repo_id: repo.verified_commit_sha for repo in status.repositories}
        if any(record.deliveries[r].draft or record.deliveries[r].commit_sha != versions[r] for r in writable):
            return
        manifest = production_manifest(self, record, project)
        tickets = [
            row for row in production_rows(self.store.db_path, requirement_id)
            if row["status"] == "TICKET_CREATED"
        ]
        if manifest.keys() - {row["resource_id"] for row in tickets}:
            return
        with self.store.connect(write=True) as conn:
            latest = self.store._load(conn, requirement_id)
            if latest.model_dump_json() != record.model_dump_json():
                return
            enqueue_publications(
                conn, record, project, "on_delivery_accepted", tickets=tickets,
                external_changes=[
                    f"- {item.change.resource_id} / {item.change.target_object} ({item.change.operation})"
                    for entries in manifest.values() for item in entries
                ],
            )

    async def tick_publications(self) -> None:
        publisher = ArtifactPublisher(self.store)
        if any(project.external_resources.resources for project in self.store.projects()):
            for record in self.store.list():
                if not record.approved_at:
                    continue
                with suppress(ValueError, KeyError, OSError, RuntimeError, sqlite3.Error):
                    self._queue_delivery_publications(record.requirement_id)
                    status = self._status_for_record(record)
                    child_states = {repo.status for repo in status.repositories if repo.role == "write"}
                    canceled = "CANCELED" in child_states and not child_states.intersection(
                        {"RUNNING", "PAUSED_HITL", "CANCELING", "CANCEL_PENDING_CLEANUP"}
                    )
                    if status.status == "accepted" or canceled:
                        await self._release_test_leases(record)
            await publisher.deliver_one()

    async def publication_worker(self) -> None:
        while True:
            with suppress(ValueError, KeyError, OSError, RuntimeError, sqlite3.Error):
                await self.tick_publications()
            await asyncio.sleep(2)

    async def flush_publications(self, requirement_id: str) -> None:
        publisher = ArtifactPublisher(self.store)
        with suppress(ValueError, KeyError, OSError, RuntimeError, sqlite3.Error):
            self._queue_delivery_publications(requirement_id)
        with suppress(ValueError, KeyError, OSError, RuntimeError, sqlite3.Error):
            await publisher.flush_for_requirement(requirement_id)

    def publication_rows(self, requirement_id: str) -> list[dict]:
        self.store.get(requirement_id)
        return ArtifactPublisher(self.store).rows(requirement_id)

    async def retry_publication(self, requirement_id: str, pub_id: str | None = None) -> list[dict]:
        record = self.store.get(requirement_id)
        project = self.store.get_project(record.project_id)
        publisher = ArtifactPublisher(self.store)
        existing = publisher.rows(requirement_id)
        blocked_frozen = any(
            row["status"] == "BLOCKED_POLICY"
            and row["milestone"] == "on_spec_frozen"
            and (pub_id is None or row["pub_id"] == pub_id)
            and (
                not row["payload_markdown"]
                or (
                    (res := project.external_resources.resources.get(row["destination_id"])) is not None
                    and external_digest(res.model_dump(mode="json")) != row["target_digest"]
                )
            )
            for row in existing
        )
        if blocked_frozen:
            with self.store.connect(write=True) as conn:
                enqueue_publications(conn, record, project, "on_spec_frozen")
        publisher.retry(requirement_id, pub_id)
        await self.flush_publications(requirement_id)
        return self.publication_rows(requirement_id)
