"""Preview and submit production tickets after independent acceptance and PR qualification."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager

from agentforge.config.loader import load_global_agent_config, resolve_org_config_path
from agentforge.contracts.external import external_digest
from agentforge.external_gate.manifest import ManifestEntry, ManifestError, build_merged_manifest
from agentforge.external_gate.reconciler import binding_digest
from agentforge.kernel import file_lock, remote_git
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.store import new_id, utc_now_iso
from agentforge.mcp_runtime.client import McpClient
from agentforge.mcp_runtime.protocol import McpOperationError
from agentforge.requirements._external_store import (
    PRODUCTION_SCHEMA,
    external_connection,
    table_exists,
)
from agentforge.requirements._publisher import safe_external_link
from agentforge.requirements._vcs import provider_for, verified_report_head
from agentforge.requirements.models import BusinessProject, RequirementRecord


def production_rows(db_path, requirement_id: str, *, lineage: bool = False) -> list[dict]:
    with external_connection(db_path) as conn:
        if not table_exists(conn, "external_prod_changes"):
            return []
        column = "lineage_id" if lineage else "requirement_id"
        return [dict(row) for row in conn.execute(
            f"SELECT * FROM external_prod_changes WHERE {column}=? ORDER BY created_at, resource_id",
            (requirement_id,),
        )]


def supersede_production(conn, old_request: str) -> None:
    if table_exists(conn, "external_prod_changes"):
        conn.execute(
            """UPDATE external_prod_changes SET status='SUPERSEDED', updated_at=?
               WHERE requirement_id=? AND status IN ('PREVIEW','APPROVED','BLOCKED')""",
            (utc_now_iso(), old_request),
        )


def production_manifest(controller, record: RequirementRecord, project: BusinessProject) -> dict[str, list[ManifestEntry]]:
    if record.entry_mode != "standard" or not record.plan or not any(
        resource.prod for resource in project.external_resources.resources.values()
    ):
        return {}
    manifest = {}
    owned = {}
    candidates = {item.repo_id: item for item in record.candidates}
    for repo in record.plan.repositories:
        run_id = record.run_ids.get(repo.repo_id)
        if repo.role != "write" or not run_id:
            continue
        candidate = candidates[repo.repo_id]
        ctrl = controller.for_run(run_id)
        run = ctrl.store.get_run(run_id)
        if run is None:
            continue
        head = run.verified_commit_sha or run.submitted_commit_sha
        if not head:
            continue
        repo_manifest = build_merged_manifest(
            candidate.path, candidate.base_commit_sha, head, project.external_resources,
            req_ids={item.id for item in record.plan.requirements if repo.repo_id in item.repo_ids},
            ac_refs={item.id for item in record.plan.acceptance if repo.repo_id in item.repo_ids},
        )
        for resource, items in repo_manifest.groups("prod").items():
            for item in items:
                key = item.physical_targets["prod"], item.change.target_object
                if owned.setdefault(key, repo.repo_id) != repo.repo_id:
                    raise ManifestError(f"Production target {key[0]}/{key[1]} is declared by two repositories")
            manifest.setdefault(resource, []).extend(items)
    return manifest


def _client(project: BusinessProject) -> McpClient:
    providers = load_global_agent_config().mcps
    project.external_resources.validate_bindings(providers)
    path = resolve_org_config_path()
    return McpClient(providers, cwd=path.parent if path else None)


class RequirementExternalProductionMixin:
    @contextmanager
    def _production_lock(self, record: RequirementRecord):
        lineage = record.lineage_id or record.requirement_id
        folder = self.store.root / "external-production"
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / external_digest(lineage)).open("ab") as handle:
            try:
                file_lock.acquire(handle.fileno())
            except BlockingIOError:
                raise ValueError("Another production operation is active for this requirement") from None
            yield

    async def _prod_qualification(self, record: RequirementRecord, project: BusinessProject) -> dict:
        status = self.status(record.requirement_id)
        trigger = project.external_resources.prod_ticket_trigger
        issues = []
        pr_states = {}
        if record.entry_mode != "standard" or status.status != "accepted":
            issues.append("Requirement acceptance is missing or stale")
        if record.plan:
            candidates = {item.repo_id: item for item in record.candidates}
            versions = {item.repo_id: item.verified_commit_sha for item in status.repositories}
            for repo in sorted(item.repo_id for item in record.plan.repositories if item.role == "write"):
                delivery = record.deliveries.get(repo)
                if (
                    repo in record.pending_deliveries or not delivery or delivery.mode != "pr" or not delivery.pr_url or delivery.draft
                    or delivery.commit_sha != versions.get(repo)
                ):
                    issues.append(f"{repo} needs a non-draft PR for the verified commit")
                    continue
                def qualify_remote():
                    candidate = candidates[repo]
                    managed = candidate.source_mode == "managed"
                    if managed:
                        item = self._managed(record.project_id, repo)
                        if (item.managed_repo_id != candidate.managed_repo_id or item.remote != candidate.remote
                                or self._managed_path(item) != candidate.path or item.status != "ready"):
                            raise ValueError("Frozen remote mismatch")
                        remote = remote_git.canonical_remote(candidate.remote or "")
                    else:
                        remote = remote_git.canonical_remote(
                            remote_git.git(candidate.path, "config", "--local", "--get-all", "remote.origin.url"),
                            require_allowed=False,
                        )
                    if delivery.remote and delivery.remote != remote:
                        raise ValueError("Frozen delivery remote mismatch")
                    remote_git.validate_checkout(candidate.path, remote, require_allowed=managed)
                    receipt = provider_for(remote).get_pr(candidate.path, delivery.pr_url)
                    ctrl = self.for_run(record.run_ids[repo])
                    run = ctrl.store.get_run(record.run_ids[repo])
                    if (run is None or run.verified_commit_sha != delivery.commit_sha
                            or run.integration_branch != delivery.source_branch
                            or not verified_report_head(candidate.path, run.run_slug, delivery.commit_sha, receipt.head)):
                        raise ValueError("Remote head does not prove the verified archive chain")
                    return receipt

                try:
                    receipt = await asyncio.to_thread(qualify_remote)
                    valid = (
                        not receipt.draft and receipt.base == delivery.target_branch
                        and receipt.source == delivery.source_branch
                        and receipt.url == delivery.pr_url
                        and (not delivery.head_commit_sha or receipt.head == delivery.head_commit_sha)
                        and ((receipt.state == "MERGED" and bool(receipt.merge_commit))
                             or (trigger == "on_pr_opened" and receipt.state == "OPEN"))
                    )
                except (KeyError, OSError, ValueError):
                    valid = False
                if not valid:
                    issues.append(f"{repo} lacks an eligible remote PR receipt")
                else:
                    pr_states[repo] = {"commit": delivery.commit_sha, "head_commit": receipt.head,
                                       "url": delivery.pr_url, "merge_commit": receipt.merge_commit}
        lineage = record.lineage_id or record.requirement_id
        for row in production_rows(self.store.db_path, lineage, lineage=True):
            if row["revision"] < record.version and (
                row["pending_apply_id"] or (row["status"] == "TICKET_CREATED" and not row["revise_disposition"])
            ):
                issues.append(f"Previous production item {row['prod_change_id']} needs resolution")
        if any(row.previous_requirement_id == record.requirement_id for row in self.store.list()):
            issues.append("A newer requirement revision exists")
        if not issues:
            drift = await self._observe_external_test(record, "R-ProductionQualification", require_lease=False)
            if drift:
                issues.append("Test environment version no longer matches acceptance evidence")
        return {
            "eligible": not issues, "issues": issues, "trigger": trigger, "prs": pr_states,
            "e2e_snapshot_revision": record.e2e_snapshot_revision,
            "external_evidence": self._test_snapshot_fields(record),
        }

    async def production_status(self, requirement_id: str) -> dict:
        record = self.store.get(requirement_id)
        project = self.store.get_project(record.project_id)
        rows = production_rows(self.store.db_path, requirement_id)
        if not any(res.prod for res in project.external_resources.resources.values()):
            return {"eligible": False, "issues": [], "plans": rows, "previous_tickets": [], "configured": False}
        qualification = await self._prod_qualification(record, project)
        previous = [
            row for row in production_rows(self.store.db_path, record.lineage_id or requirement_id, lineage=True)
            if row["revision"] < record.version and (row["status"] == "TICKET_CREATED" or row["pending_apply_id"])
        ]
        providers = load_global_agent_config().mcps
        inputs = {}
        for name, resource in project.external_resources.resources.items():
            provider = providers.get(resource.provider_id)
            binding = provider.credentials.get("prod_ticket") if provider else None
            if resource.prod and binding and binding.allow_ephemeral_prompt:
                inputs[name] = binding.env_vars
        return {
            **qualification, "plans": rows, "previous_tickets": previous,
            "configured": True, "credential_inputs": inputs,
        }

    async def preview_production(self, requirement_id: str, credentials: dict | None = None) -> dict:
        record = self.store.get(requirement_id)
        project = self.store.get_project(record.project_id)
        grouped = production_manifest(self, record, project)
        if not grouped:
            return await self.production_status(requirement_id)
        with self._production_lock(record):
            client = _client(project)
            await self._reconcile_production(record, project, client, credentials or {})
            qualification = await self._prod_qualification(record, project)
            rows = production_rows(self.store.db_path, requirement_id)
            for name, entries in sorted(grouped.items()):
                resource = project.external_resources.resources[name]
                if any(row["resource_id"] == name and row["pending_apply_id"] for row in rows):
                    continue
                digest = external_digest([item.provider_payload() for item in entries])
                if any(row["resource_id"] == name and row["manifest_digest"] == digest and row["status"] == "TICKET_CREATED" for row in rows):
                    continue
                ephemeral = (credentials or {}).get(name)
                version = (await client.call(resource, "af_inspect", {}, environment="prod", scope="prod_ticket", ephemeral=ephemeral))["current_version"]
                plan = await client.call(
                    resource, "af_plan", {"change_spec": {"changes": [item.provider_payload() for item in entries]}},
                    environment="prod", scope="prod_ticket", ephemeral=ephemeral,
                )
                if plan["expected_version"] != version:
                    raise ValueError("Production version changed during preview")
                bound = qualification | {"binding_digest": binding_digest(resource, client)}
                approval = external_digest([requirement_id, record.version, name, digest, bound, plan["plan_id"], plan["plan_hash"], version])
                blocked = not plan["diff_items"] or any(
                    check["severity"] == "blocker" and not check["passed"] for check in plan["static_checks"]
                )
                plan_key = new_id("prod")
                now = utc_now_iso()
                with external_connection(self.store.db_path, write=True) as conn:
                    for stmt in PRODUCTION_SCHEMA:
                        conn.execute(stmt)
                    conn.execute(
                        """UPDATE external_prod_changes SET status='SUPERSEDED', updated_at=?
                           WHERE requirement_id=? AND resource_id=? AND status IN ('PREVIEW','APPROVED','BLOCKED')""",
                        (now, requirement_id, name),
                    )
                    conn.execute(
                        """INSERT INTO external_prod_changes (
                           prod_change_id, requirement_id, lineage_id, revision, resource_id, physical_target_key,
                           provider_id, manifest_digest, qualification_snapshot_json, provider_plan_id, plan_hash,
                           expected_version, diff_json, idempotency_key, status, approval_digest, created_at, updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            plan_key, requirement_id, record.lineage_id or requirement_id, record.version, name,
                            resource.prod.physical_target_key, resource.provider_id, digest, json.dumps(bound, sort_keys=True),
                            plan["plan_id"], plan["plan_hash"], version, json.dumps(plan["diff_items"], ensure_ascii=False),
                            external_digest([plan_key, "ticket_submit"]), "BLOCKED" if blocked else "PREVIEW", approval, now, now,
                        ),
                    )
                self._event_log(requirement_id).append("external.production_preview", payload={
                    "resource_id": name, "plan_id": plan_key, "plan_hash": plan["plan_hash"], "expected_version": version,
                })
        return await self.production_status(requirement_id)

    async def submit_production(
        self, requirement_id: str, plan_id: str, digest: str, actor: str,
        credentials: dict | None = None,
    ) -> dict:
        record = self.store.get(requirement_id)
        project = self.store.get_project(record.project_id)
        credentials = credentials or {}
        with self._production_lock(record):
            client = _client(project)
            await self._reconcile_production(record, project, client, credentials)
            row = next((r for r in production_rows(self.store.db_path, requirement_id) if r["prod_change_id"] == plan_id), None)
            if row is None or row["approval_digest"] != digest or row["status"] not in {"PREVIEW", "TICKET_CREATED"}:
                raise ValueError("A current production preview and approval digest are required")
            if row["status"] == "TICKET_CREATED":
                return row
            qualification = await self._prod_qualification(self.store.get(requirement_id), project)
            if not qualification["eligible"]:
                raise ValueError("Production ticket is ineligible: " + "; ".join(qualification["issues"]))
            resource = project.external_resources.resources[row["resource_id"]]
            bound = qualification | {"binding_digest": binding_digest(resource, client)}
            if json.loads(row["qualification_snapshot_json"]) != bound:
                raise ValueError("Production eligibility or resource policy changed. Preview again.")
            changes = production_manifest(self, record, project).get(row["resource_id"], [])
            if external_digest([item.provider_payload() for item in changes]) != row["manifest_digest"]:
                raise ValueError("Accepted external contract changed. Preview again.")
            ephemeral = credentials.get(row["resource_id"])
            version = (await client.call(resource, "af_inspect", {}, environment="prod", scope="prod_ticket", ephemeral=ephemeral))["current_version"]
            if version != row["expected_version"]:
                raise ValueError("Production environment version changed. Preview again.")
            state = "pending_release" if qualification["trigger"] == "on_pr_opened" else "ready"
            key = row["idempotency_key"]
            with external_connection(self.store.db_path, write=True) as conn:
                changed = conn.execute(
                    """UPDATE external_prod_changes SET status='APPLYING', pending_apply_id=?, approved_by=?,
                       approved_at=?, ticket_state=?, updated_at=? WHERE prod_change_id=? AND status='PREVIEW'""",
                    (key, redact_text(actor), utc_now_iso(), state, utc_now_iso(), plan_id),
                ).rowcount
                if changed != 1:
                    raise ValueError("Production plan was superseded")
            self._event_log(requirement_id).append("external.ticket_submitting", payload={
                "plan_id": plan_id, "actor": actor, "approval_digest": digest, "expected_version": version,
            })
            try:
                receipt = await client.call(
                    resource, "af_apply", {
                        "plan_id": row["provider_plan_id"], "mode": "ticket_submit", "idempotency_key": key,
                        "expected_version": version, "ticket_state": state,
                    }, environment="prod", scope="prod_ticket", ephemeral=ephemeral,
                )
                self._record_ticket(row, receipt)
            except (McpOperationError, ValueError) as exc:
                self._mark_prod_pending(row, getattr(exc, "code", "ERR_INTERNAL"))
        self._queue_delivery_publications(requirement_id)
        return next(r for r in production_rows(self.store.db_path, requirement_id) if r["prod_change_id"] == plan_id)

    def _record_ticket(self, row: dict, receipt: dict) -> None:
        if receipt.get("apply_status") != "ticket_created":
            raise ValueError("Provider returned an invalid ticket receipt")
        link = safe_external_link(receipt["ticket_url"])
        with external_connection(self.store.db_path, write=True) as conn:
            conn.execute(
                """UPDATE external_prod_changes SET status='TICKET_CREATED', pending_apply_id=NULL,
                   ticket_id=?, ticket_url=?, ticket_status=?, updated_at=?, last_error=NULL
                   WHERE prod_change_id=? AND pending_apply_id=?""",
                (receipt["ticket_id"], link, receipt["ticket_status"], utc_now_iso(), row["prod_change_id"], row["idempotency_key"]),
            )
        self._event_log(row["requirement_id"]).append("external.ticket_created", payload={
            "resource_id": row["resource_id"], "ticket_id": receipt["ticket_id"], "ticket_url": link,
        })

    def _mark_prod_pending(self, row: dict, error: str) -> None:
        with external_connection(self.store.db_path, write=True) as conn:
            conn.execute(
                """UPDATE external_prod_changes SET status='UNKNOWN_PENDING_RECONCILE', last_error=?, updated_at=?
                   WHERE prod_change_id=? AND pending_apply_id IS NOT NULL""",
                (error, utc_now_iso(), row["prod_change_id"]),
            )

    async def _reconcile_production(self, record: RequirementRecord, project: BusinessProject, client: McpClient, credentials: dict) -> None:
        for row in production_rows(self.store.db_path, record.requirement_id):
            if not row["pending_apply_id"]:
                continue
            name = row["resource_id"]
            resource = project.external_resources.resources.get(name)
            previous = json.loads(row["qualification_snapshot_json"])
            if resource is None or binding_digest(resource, client) != previous["binding_digest"]:
                self._mark_prod_pending(row, "ERR_UNAUTHORIZED")
                continue
            try:
                result = await client.call(
                    resource, "af_get_apply_status", {"idempotency_key": row["pending_apply_id"]},
                    environment="prod", scope="prod_ticket", ephemeral=credentials.get(name),
                )
                if result["status"] == "applied":
                    self._record_ticket(row, result.get("receipt", {}))
                elif result["status"] in {"not_found", "failed"}:
                    with external_connection(self.store.db_path, write=True) as conn:
                        conn.execute(
                            """UPDATE external_prod_changes SET status='FAILED', pending_apply_id=NULL, updated_at=?
                               WHERE prod_change_id=? AND pending_apply_id=?""",
                            (utc_now_iso(), row["prod_change_id"], row["pending_apply_id"]),
                        )
                else:
                    self._mark_prod_pending(row, "Provider has no definitive ticket receipt")
            except (McpOperationError, ValueError) as exc:
                self._mark_prod_pending(row, getattr(exc, "code", "ERR_INTERNAL"))

    def dispose_production_ticket(self, requirement_id: str, plan_id: str, disposition: str, actor: str) -> None:
        if disposition not in {"keep", "cancel_requested", "incremental_needed"}:
            raise ValueError("Select a valid ticket disposition")
        record = self.store.get(requirement_id)
        with self._production_lock(record), external_connection(self.store.db_path, write=True) as conn:
            if not table_exists(conn, "external_prod_changes") or not conn.execute(
                """UPDATE external_prod_changes SET revise_disposition=?, updated_at=?
                WHERE prod_change_id=? AND lineage_id=? AND revision<? AND status='TICKET_CREATED'""",
                (disposition, utc_now_iso(), plan_id, record.lineage_id or requirement_id, record.version),
            ).rowcount:
                raise ValueError("Previous production ticket not found")
        self._event_log(requirement_id).append("external.ticket_disposition", payload={
            "plan_id": plan_id, "disposition": disposition, "actor": actor,
        })
