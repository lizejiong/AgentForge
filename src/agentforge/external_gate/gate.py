"""Version-bound previews, human decisions and write-ahead execution for test changes."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from agentforge.config.external import ProjectExternalResource
from agentforge.contracts.external import ExternalDriftEvidence, external_digest
from agentforge.external_gate.lease import ExternalTestLeases
from agentforge.external_gate.manifest import ManifestEntry, MergedManifest
from agentforge.external_gate.reconciler import ExternalReconciler, binding_digest
from agentforge.kernel.external_store import ExternalStore
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.store import EventLog, RunRecord, new_id, utc_now_iso
from agentforge.mcp_runtime.client import McpClient
from agentforge.mcp_runtime.protocol import McpOperationError


@dataclass(frozen=True)
class GateResult:
    state: str
    message: str = ""
    digest: str = ""
    plans: list[dict] = field(default_factory=list)


class ExternalChangeGate:
    def __init__(
        self, journal: ExternalStore, client: McpClient, resources: dict[str, ProjectExternalResource],
        events: EventLog, *, leases: ExternalTestLeases | None = None,
    ) -> None:
        self.journal = journal
        self.client = client
        self.resources = resources
        self.events = events
        self.leases = leases or ExternalTestLeases()
        self.reconciler = ExternalReconciler(journal, client, resources, events)

    async def _version(self, res: ProjectExternalResource, entries: list[ManifestEntry] | None = None) -> str:
        snapshot = await self.client.call(
            res, "af_inspect", {"target_objects": [item.change.target_object for item in entries]} if entries else {},
        )
        return snapshot["current_version"]

    async def observe(self, run_id: str, owner: str, failed_check: str = "") -> list[ExternalDriftEvidence]:
        applied = [row for row in self.journal.executions(run_id) if row["status"] == "APPLIED"]
        latest = {row["physical_target_key"]: row for row in applied}
        evidence = []
        plans = {plan["plan_record_id"]: plan for plan in self.journal.plans(run_id)} if applied else {}
        for row in latest.values():
            resource = self.resources.get(row["resource_id"])
            observed = None
            lease_valid = False
            original = plans.get(row["plan_record_id"])
            if (
                resource and resource.test and original and resource.provider_id in self.client.providers
                and binding_digest(resource, self.client) == original["binding_digest"]
            ):
                lease_valid = self.leases.check(resource, owner)
                try:
                    observed = await self._version(resource)
                except McpOperationError:
                    pass
            if not lease_valid or observed != row["after_version"]:
                evidence.append(ExternalDriftEvidence(
                    resource_id=row["resource_id"], physical_target_key=row["physical_target_key"],
                    expected_version=row["after_version"], observed_version=observed,
                    related_apply_id=row["apply_record_id"], failed_check=failed_check,
                    observation_status="confirmed_drift" if observed and observed != row["after_version"] else "unobserved_pending",
                    summary="External environment version changed" if observed != row["after_version"] else "External test lease is unavailable",
                ))
        return evidence

    async def _preview(
        self, run: RunRecord, revision: int, head: str, manifest: MergedManifest,
        groups: dict[str, list[ManifestEntry]], versions: dict[str, str], credentials: dict[str, dict[str, str]],
    ) -> list[dict]:
        rows = []
        now = utc_now_iso()
        for name, items in groups.items():
            resource = self.resources[name]
            provider = self.client.providers[resource.provider_id]
            if not {"af_inspect", "af_plan", "af_apply", "af_get_apply_status"} <= resource.tools(provider):
                raise McpOperationError("ERR_UNAUTHORIZED", "Resource does not allow the complete change protocol")
            result = await self.client.call(
                resource, "af_plan", {
                    "change_spec": {"changes": [item.provider_payload() for item in items]},
                    "require_snapshot_ref": True,
                }, scope="test_apply", ephemeral=credentials.get(name),
            )
            if result["expected_version"] != versions[name]:
                raise McpOperationError("ERR_VERSION_CONFLICT", "Test state changed during preview. Refresh the gate.")
            blocked = (
                not result["diff_items"]
                or any(not check["passed"] and check["severity"] == "blocker" for check in result["static_checks"])
                or (result["reversible"] and "af_rollback" not in resource.tools(provider))
            )
            binding = binding_digest(resource, self.client)
            changes = {item.change.change_id: item.payload_digest for item in items}
            digest = external_digest([
                revision, run.run_id, run.current_cycle, head, manifest.digest, changes,
                resource.test.physical_target_key, binding, versions[name], result["plan_id"], result["plan_hash"],
            ])
            rows.append({
                "plan_record_id": new_id("extplan"), "run_id": run.run_id, "cycle": run.current_cycle,
                "requirement_revision": revision, "candidate_head_sha": head, "manifest_digest": manifest.digest,
                "payload_digests_json": json.dumps(changes), "binding_digest": binding,
                "resource_id": name, "physical_target_key": resource.test.physical_target_key,
                "provider_id": resource.provider_id, "provider_plan_id": result["plan_id"],
                "plan_hash": result["plan_hash"], "expected_version": versions[name], "risk_level": result["risk_level"],
                "reversible": result["reversible"], "snapshot_ref": result.get("snapshot_ref"),
                "static_checks_json": json.dumps(result["static_checks"], ensure_ascii=False),
                "diff_json": json.dumps(result["diff_items"], ensure_ascii=False),
                "approval_status": "BLOCKED" if blocked else "PENDING", "approval_digest": digest,
                "created_at": now, "updated_at": now,
            })
        self.journal.save_plans(run.run_id, rows)
        for row in rows:
            self.events.append("external.preview", payload={
                key: row[key] for key in (
                    "plan_record_id", "resource_id", "candidate_head_sha", "risk_level",
                    "plan_hash", "expected_version", "approval_status",
                )
            })
        return rows

    async def evaluate_test(
        self, run: RunRecord, revision: int, owner: str, head: str, manifest: MergedManifest,
        *,
        apply: bool,
        approved_digest: str = "",
        actor: str = "",
        rejected_reason: str = "",
        credentials: dict[str, dict[str, str]] | None = None,
        check_head=None,
    ) -> GateResult:
        credentials = credentials or {}
        pending = await self.reconciler.reconcile_pending(run.run_id, credentials)
        if pending:
            return GateResult("external_reconcile_auth", "Unresolved external execution: " + ", ".join(pending))
        groups = manifest.groups("test")
        previous_rows = self.journal.executions(run.run_id) if apply else []
        prior = [row for row in previous_rows if row["status"] == "APPLIED"]
        partial = [row for row in previous_rows if row["status"] in {"PARTIALLY_APPLIED", "ROLLBACK_BLOCKED"}]
        current = [row for row in prior if row["manifest_digest"] == manifest.digest]
        applied = {row["resource_id"]: row for row in current}
        failed_after_apply = bool(current) and any(
            row["status"] in {"FAILED_NOT_APPLIED", "PARTIALLY_APPLIED", "ROLLBACK_DONE"}
            and row["manifest_digest"] == manifest.digest
            and row["updated_at"] > max(item["updated_at"] for item in current)
            for row in previous_rows
        )
        if apply and (len(prior) != len(current) or partial or failed_after_apply):
            keep = "" if failed_after_apply else manifest.digest
            blocked = await self.reconciler.compensate(run.run_id, credentials, keep=keep)
            if blocked:
                return GateResult("external_rollback_blocked", "External compensation requires attention: " + ", ".join(blocked))
            if failed_after_apply:
                applied.clear()
        if not groups:
            return GateResult("ready")
        if apply:
            self.leases.claim_objects(owner, run.run_id, {
                (entry.physical_targets["test"], entry.change.target_object)
                for entries in groups.values() for entry in entries
            })
        if applied and apply:
            for name in applied:
                await self.leases.acquire(self.client, self.resources[name], owner, run.run_id, ephemeral=credentials.get(name))
            drift = await self.observe(run.run_id, owner)
            if drift:
                self.events.append("external.drift", payload={"observations": [item.model_dump() for item in drift]})
                return GateResult("external_drift", "Test environment drifted since the approved execution")
        outstanding = groups if not apply else {name: entries for name, entries in groups.items() if name not in applied}
        if not outstanding:
            return GateResult("ready")
        versions = {name: await self._version(self.resources[name], items) for name, items in outstanding.items()}
        rows = [
            row for row in self.journal.plans(run.run_id)
            if row["approval_status"] in {"PENDING", "APPROVED", "AUTO_APPROVED", "BLOCKED"}
            and row["cycle"] == run.current_cycle and row["candidate_head_sha"] == head
            and row["manifest_digest"] == manifest.digest
        ]
        if not outstanding.keys() <= {row["resource_id"] for row in rows} or any(
            row["expected_version"] != versions[row["resource_id"]]
            or row["binding_digest"] != binding_digest(self.resources[row["resource_id"]], self.client)
            or row["requirement_revision"] != revision
            for row in rows if row["resource_id"] in outstanding
        ):
            rows = await self._preview(run, revision, head, manifest, outstanding, versions, credentials)
        digest = external_digest([row["approval_digest"] for row in rows])
        if any(row["approval_status"] == "BLOCKED" for row in rows):
            return GateResult("external_policy_blocked", "Provider preview did not pass static validation", digest, rows)
        if not apply:
            return GateResult("preview", digest=digest, plans=rows)
        pending_rows = [row for row in rows if row["approval_status"] == "PENDING"]
        if pending_rows:
            keys = [row["plan_record_id"] for row in pending_rows]
            if rejected_reason and approved_digest == digest:
                self.journal.decide(keys, "REJECTED", actor=actor, reason=redact_text(rejected_reason))
                self.events.append("external.rejected", payload={"actor": actor, "approval_digest": digest})
                return GateResult("rework", rejected_reason)
            auto = all(
                self.resources[row["resource_id"]].test.approval_policy == "auto_low_risk"
                and row["risk_level"] == "low" and row["reversible"]
                and all(item.change.operation not in {"delete", "revoke"} for item in groups[row["resource_id"]])
                for row in pending_rows
            )
            if (approved_digest != digest or not actor) and not auto:
                return GateResult("external_change_approval", "Approve the version-bound test changes", digest, rows)
            status = "AUTO_APPROVED" if auto and approved_digest != digest else "APPROVED"
            approved_by = "kernel:auto_low_risk" if status == "AUTO_APPROVED" else actor
            self.journal.decide(keys, status, actor=approved_by)
            self.events.append("external.approved", payload={"actor": approved_by, "approval_digest": digest})
        for row in rows:
            name = row["resource_id"]
            if name not in outstanding:
                continue
            if check_head is not None and check_head() != head:
                return GateResult("external_refresh", "Candidate commit changed before external execution")
            resource = self.resources[name]
            lease = await self.leases.acquire(self.client, resource, owner, run.run_id, ephemeral=credentials.get(name))
            key = external_digest([row["plan_record_id"], "direct_apply"])
            self.journal.reserve(row, key)
            self.events.append("external.apply_started", payload={"resource_id": name, "apply_id": key, "mode": "direct_apply"})
            try:
                receipt = await self.client.call(
                    resource, "af_apply", {
                        "plan_id": row["provider_plan_id"], "mode": "direct_apply", "idempotency_key": key,
                        "expected_version": row["expected_version"],
                        "metadata": {"lease_token": lease} if lease else {},
                    }, scope="test_apply", ephemeral=credentials.get(name),
                )
                if receipt["apply_status"] != "applied":
                    raise McpOperationError("ERR_INTERNAL", "Provider returned a non-test receipt")
            except McpOperationError as exc:
                self.journal.apply_state(key, "UNKNOWN_PENDING_RECONCILE", error=exc.code)
                return GateResult("external_reconcile_auth", "External execution requires reconciliation")
            self.journal.applied(key, receipt)
            self.events.append("external.applied", payload={
                "resource_id": name, "apply_id": key, "expected_version": row["expected_version"],
                "after_version": receipt["after_version"],
            })
        return GateResult("ready", digest=digest, plans=rows)
