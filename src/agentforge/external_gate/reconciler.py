"""Resolve interrupted external writes and compensate verified test changes."""

from __future__ import annotations

from collections.abc import Mapping

from agentforge.config.external import ProjectExternalResource
from agentforge.contracts.external import external_digest
from agentforge.kernel.external_store import ExternalStore
from agentforge.kernel.store import EventLog
from agentforge.mcp_runtime.client import McpClient
from agentforge.mcp_runtime.protocol import McpOperationError


def binding_digest(resource: ProjectExternalResource, client: McpClient) -> str:
    return external_digest([resource.model_dump(mode="json"), client.providers[resource.provider_id].model_dump(mode="json")])


class ExternalReconciler:
    def __init__(
        self, store: ExternalStore, client: McpClient,
        resources: Mapping[str, ProjectExternalResource], event_log: EventLog,
    ) -> None:
        self.store = store
        self.client = client
        self.resources = resources
        self.events = event_log

    def _resource(self, row: dict, plans: dict[str, dict]) -> ProjectExternalResource:
        resource = self.resources.get(row["resource_id"])
        plan = plans.get(row["plan_record_id"])
        if (
            resource is None or resource.test is None or plan is None
            or resource.provider_id not in self.client.providers
            or plan["binding_digest"] != binding_digest(resource, self.client)
        ):
            raise McpOperationError("ERR_UNAUTHORIZED", "External binding changed with an unresolved execution")
        return resource

    async def reconcile_pending(self, run_id: str, credentials: dict[str, dict[str, str]]) -> list[str]:
        rows = [row for row in self.store.executions(run_id) if row["pending_apply_id"] or row["status"] == "ROLLING_BACK"]
        if not rows:
            return []
        plans = {row["plan_record_id"]: row for row in self.store.plans(run_id)}
        blocked = []
        for row in rows:
            key = row["idempotency_key"]
            try:
                resource = self._resource(row, plans)
                ephemeral = credentials.get(resource.resource_id)
                if row["status"] == "ROLLING_BACK":
                    await self._rollback(row, resource, ephemeral)
                    continue
                receipt = await self.client.call(
                    resource, "af_get_apply_status", {"idempotency_key": key},
                    scope="test_apply", ephemeral=ephemeral,
                )
                if receipt["status"] == "applied" and (receipt.get("receipt") or {}).get("apply_status") == "applied":
                    self.store.applied(key, receipt["receipt"])
                elif receipt["status"] in {"not_found", "failed"}:
                    self.store.apply_state(key, "FAILED_NOT_APPLIED", clear_pending=True)
                elif receipt["status"] == "partially_applied" and receipt.get("observed_version"):
                    version = receipt["observed_version"]
                    self.store.apply_state(key, "PARTIALLY_APPLIED", clear_pending=True, observed_version=version)
                    await self._rollback({**row, "after_version": version}, resource, ephemeral)
                else:
                    self.store.apply_state(key, "UNKNOWN_PENDING_RECONCILE")
                    blocked.append(resource.resource_id)
                self.events.append("external.reconciled", payload={"resource_id": resource.resource_id, "status": receipt["status"]})
            except McpOperationError as exc:
                blocked.append(row["resource_id"])
                latest = next(item for item in self.store.executions(run_id) if item["idempotency_key"] == key)
                if latest["pending_apply_id"]:
                    self.store.apply_state(key, "UNKNOWN_PENDING_RECONCILE", error=exc.code)
        return blocked

    async def compensate(self, run_id: str, credentials: dict[str, dict[str, str]], *, keep: str = "") -> list[str]:
        blocked = await self.reconcile_pending(run_id, credentials)
        if blocked:
            return blocked
        plans = {row["plan_record_id"]: row for row in self.store.plans(run_id)}
        for row in reversed(self.store.executions(run_id)):
            if row["status"] not in {"APPLIED", "PARTIALLY_APPLIED", "ROLLING_BACK", "ROLLBACK_BLOCKED"}:
                continue
            if keep and row["manifest_digest"] == keep and row["status"] == "APPLIED":
                continue
            try:
                resource = self._resource(row, plans)
                await self._rollback(row, resource, credentials.get(row["resource_id"]))
            except McpOperationError:
                blocked.append(row["resource_id"])
        return blocked

    async def _rollback(self, row: dict, resource: ProjectExternalResource, ephemeral: dict | None) -> None:
        key = row["idempotency_key"]
        if not row["reversible"] or not row["snapshot_id"] or not row["after_version"]:
            self.store.rollback_state(key, "ROLLBACK_BLOCKED", error="A verified reversible snapshot is required")
            raise McpOperationError("ERR_NOT_REVERSIBLE", "Test rollback requires a verified reversible snapshot")
        rollback_key = row["rollback_idempotency_key"] or external_digest([key, "rollback"])
        self.store.rollback_state(key, "ROLLING_BACK", rollback_key=rollback_key)
        try:
            await self.client.call(
                resource, "af_rollback", {
                    "snapshot_id": row["snapshot_id"], "idempotency_key": rollback_key,
                    "expected_current_version": row["after_version"],
                }, scope="test_apply", ephemeral=ephemeral,
            )
        except McpOperationError as exc:
            if exc.code in {"ERR_VERSION_CONFLICT", "ERR_NOT_REVERSIBLE"}:
                self.store.rollback_state(key, "ROLLBACK_BLOCKED", error=exc.code)
            raise
        self.store.rollback_state(key, "ROLLBACK_DONE")
        self.events.append("external.rolled_back", payload={"resource_id": resource.resource_id, "apply_id": key})
