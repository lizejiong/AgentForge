"""Requirement-wide test environment evidence shared by integration, E2E and delivery."""

from __future__ import annotations

import json

from agentforge.config.loader import load_global_agent_config, resolve_org_config_path
from agentforge.contracts.external import (
    ExternalDriftEvidence,
    ExternalStateObservation,
    external_digest,
)
from agentforge.external_gate.lease import ExternalTestLeases
from agentforge.kernel.external_store import ExternalStore
from agentforge.mcp_runtime.client import McpClient
from agentforge.mcp_runtime.protocol import McpOperationError
from agentforge.requirements.models import RequirementRecord


class RequirementExternalEvidenceMixin:
    def _external_runs(self, record: RequirementRecord) -> dict[str, dict]:
        rows = []
        for candidate in record.candidates:
            run_id = record.run_ids.get(candidate.repo_id)
            if run_id:
                db = candidate.path / ".agentforge" / "state" / "agentforge.db"
                rows.extend(ExternalStore(db).executions(run_id))
        latest = {}
        for row in sorted(rows, key=lambda row: (row["updated_at"], row["apply_record_id"])):
            if row["status"] == "APPLIED":
                latest[row["physical_target_key"]] = row
        return {row["resource_id"]: row for row in latest.values()}

    def _test_snapshot_fields(self, record: RequirementRecord) -> dict:
        rows = self._external_runs(record)
        extra = record.external_test_baseline
        return {
            "external_env_targets": {name: value.physical_target_key for name, value in extra.items()} | {
                name: row["physical_target_key"] for name, row in rows.items()
            },
            "external_env_versions": {name: value.current_version for name, value in extra.items()} | {
                name: row["after_version"] for name, row in rows.items()
            },
            "external_receipt_digests": {
                name: external_digest(json.loads(row["receipt_json"])) for name, row in rows.items()
            },
        }

    async def _prepare_external_e2e(self, record: RequirementRecord) -> RequirementRecord:
        project = self.store.get_project(record.project_id)
        if not project.external_resources.resources:
            return record
        providers = load_global_agent_config().mcps
        path = resolve_org_config_path()
        mcp = McpClient(providers, cwd=path.parent if path else None)
        leases = ExternalTestLeases(self.store.root)
        manual_baseline = {}
        applied = self._external_runs(record)
        for name, resource in project.external_resources.resources.items():
            provider = providers.get(resource.provider_id)
            if not resource.test or not provider or "af_inspect" not in resource.tools(provider):
                continue
            if record.entry_mode != "verify" and resource.test.isolation_mode == "shared_lease":
                await leases.acquire(mcp, resource, record.requirement_id, "e2e")
            if name not in applied and name not in record.external_test_baseline:
                result = await mcp.call(resource, "af_inspect", {})
                manual_baseline[name] = ExternalStateObservation(
                    physical_target_key=resource.test.physical_target_key, current_version=result["current_version"],
                )
        if manual_baseline:
            def freeze(row: RequirementRecord) -> None:
                if row.e2e_snapshot_revision != record.e2e_snapshot_revision:
                    raise ValueError("Acceptance scope changed while observing the test environment")
                for name, observed in manual_baseline.items():
                    row.external_test_baseline.setdefault(name, observed)

            return self.store.update(record.requirement_id, freeze)
        return record

    async def _observe_external_test(
        self, record: RequirementRecord, step: str, *, require_lease: bool = True,
    ) -> list[ExternalDriftEvidence]:
        applied = self._external_runs(record)
        rows = {
            name: {
                "physical_target_key": baseline.physical_target_key,
                "after_version": baseline.current_version,
                "apply_record_id": None,
            } for name, baseline in record.external_test_baseline.items()
        } | applied
        if not rows:
            return []
        project = self.store.get_project(record.project_id)
        providers = load_global_agent_config().mcps
        path = resolve_org_config_path()
        mcp = McpClient(providers, cwd=path.parent if path else None)
        leases = ExternalTestLeases(self.store.root)
        evidence = []
        for name, row in rows.items():
            resource = project.external_resources.resources.get(name)
            expected = row["after_version"]
            version = None
            lease_ok = False
            if resource and resource.test and resource.test.physical_target_key == row["physical_target_key"]:
                lease_ok = not require_lease or record.entry_mode == "verify" or leases.check(resource, record.requirement_id)
                try:
                    version = (await mcp.call(resource, "af_inspect", {}))["current_version"]
                except McpOperationError:
                    pass
            if version != expected or not lease_ok:
                evidence.append(ExternalDriftEvidence(
                    resource_id=name, physical_target_key=row["physical_target_key"],
                    expected_version=expected, observed_version=version, related_apply_id=row["apply_record_id"],
                    failed_check=step, observation_status="confirmed_drift" if version and version != expected else "unobserved_pending",
                    owner_hint="test environment owner",
                    summary="Test environment version or evidence lease could not be confirmed",
                ))
        if evidence:
            self.store.update(record.requirement_id, lambda row: setattr(row, "external_drift", evidence))
            self._event_log(record.requirement_id).append("external.drift", step_key=step, payload={
                "observations": [item.model_dump(mode="json") for item in evidence],
            })
        return evidence

    async def _release_test_leases(self, record: RequirementRecord) -> None:
        project = self.store.get_project(record.project_id)
        if not any(resource.test and resource.test.isolation_mode == "shared_lease" for resource in project.external_resources.resources.values()):
            return
        config = load_global_agent_config()
        mcp = McpClient(config.mcps)
        leases = ExternalTestLeases(self.store.root)
        for resource in project.external_resources.resources.values():
            try:
                await leases.release(mcp, resource, record.requirement_id)
            except McpOperationError as exc:
                self._event_log(record.requirement_id).append("external.lease_release_pending", payload={
                    "resource_id": resource.resource_id, "error_code": exc.code,
                })
