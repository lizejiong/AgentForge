"""Adapters between Run orchestration and the external governance protocol."""

from __future__ import annotations

from pathlib import Path

from agentforge.config.loader import resolve_org_config_path
from agentforge.config.schema import AgentForgeConfig
from agentforge.contracts.impl import TaskDAGArtifact
from agentforge.external_gate.gate import ExternalChangeGate, GateResult
from agentforge.external_gate.lease import ExternalTestLeases
from agentforge.external_gate.manifest import ManifestError, MergedManifest, build_merged_manifest
from agentforge.kernel.external_store import ExternalStore
from agentforge.kernel.gates import run_diff_secret_scan, run_scope_guard
from agentforge.kernel.store import EventLog, StateStore
from agentforge.mcp_runtime.client import McpClient
from agentforge.mcp_runtime.protocol import McpOperationError
from agentforge.stages.context import StageContext


def make_gate(store: StateStore, config: AgentForgeConfig, events: EventLog, hub_root: str | None) -> ExternalChangeGate:
    path = resolve_org_config_path()
    return ExternalChangeGate(
        ExternalStore(store.db_path), McpClient(config.agent.mcps, cwd=path.parent if path else None),
        config.external_resources.resources, events, leases=ExternalTestLeases(Path(hub_root) if hub_root else None),
    )


def _gate(ctx: StageContext) -> ExternalChangeGate:
    return make_gate(ctx.store, ctx.config, ctx.event_log, ctx.extra_state.get("external_hub_root"))


def owner_id(ctx: StageContext) -> str:
    return str(ctx.extra_state.get("requirement_id") or ctx.run.run_id)


def has_test_governance(ctx: StageContext) -> bool:
    selected = ctx.config.project.external_resource_ids
    return any(
        res.test and "af_apply" in res.tools(ctx.config.agent.mcps[res.provider_id])
        and (selected is None or res.resource_id in selected)
        for res in ctx.config.external_resources.resources.values()
    )


def candidate_manifest(ctx: StageContext, dag: TaskDAGArtifact | None = None) -> MergedManifest:
    if not ctx.config.external_resources.resources or ctx.run.entry_mode == "verify":
        return MergedManifest()
    ownership = None
    if dag is not None:
        ownership = {task.id: task.external_change_targets for task in dag.tasks}
        # Earlier task ownership remains valid for carried-forward declarations.
        for step in ctx.store.list_steps(ctx.run.run_id):
            if step.cycle < ctx.run.current_cycle and step.step_key.startswith("S2-Task:") and step.status == "COMPLETED":
                task_id = step.step_key.split(":", 1)[1]
                ownership.setdefault(task_id, None)
    req_ids = ctx.extra_state.get("external_req_ids")
    ac_refs = ctx.extra_state.get("external_ac_ids")
    return build_merged_manifest(
        ctx.integration_dir, ctx.run.base_commit_sha, ctx.git.get_head_sha(ctx.integration_dir),
        ctx.config.external_resources, selected=ctx.config.project.external_resource_ids,
        ownership=ownership, req_ids=set(req_ids) if req_ids else None, ac_refs=set(ac_refs) if ac_refs else None,
    )


def plan_target_errors(ctx: StageContext, dag: TaskDAGArtifact) -> list[str]:
    owners = {}
    errors = []
    config = ctx.config
    for task in dag.tasks:
        for target in task.external_change_targets:
            name, sep, obj = target.partition(":")
            resource = config.external_resources.resources.get(name)
            selected = config.project.external_resource_ids
            if not sep or not obj or resource is None or (selected is not None and name not in selected):
                errors.append(f"{task.id} references an unbound external resource: {target}")
                continue
            for binding in (resource.test, resource.prod):
                if binding is None:
                    continue
                key = task.wave or 1, binding.physical_target_key, obj
                previous = owners.setdefault(key, task.id)
                if previous != task.id:
                    errors.append(f"Wave tasks {previous} and {task.id} both own {target}")
    return errors


async def ensure_test_changes(ctx: StageContext, manifest: MergedManifest) -> GateResult:
    apply = bool(ctx.extra_state.get("include_stage3", True))
    if ctx.run.entry_mode == "verify" or not ctx.config.external_resources.resources:
        return GateResult("ready")
    if apply and manifest.groups("test") and not ctx.config.project.test:
        ctx.escalate("S2-ExternalChangeGate", "ESCALATED_CHECK_FAILED", "Configure project.test before applying test changes")
    step = "S2-ExternalChangeGate" if ctx.run.current_stage == "stage2" else "S3-ExternalChangeGate"
    head = ctx.git.get_head_sha(ctx.integration_dir)
    credentials = ctx.extra_state.get("external_credentials", {})
    try:
        result = await _gate(ctx).evaluate_test(
            ctx.run, int(ctx.extra_state.get("requirement_revision") or 1), owner_id(ctx), head, manifest,
            apply=apply, approved_digest=ctx.extra_state.pop("external_approval_digest", ""),
            actor=ctx.extra_state.pop("external_actor", ""),
            rejected_reason=ctx.extra_state.pop("external_rejected_reason", ""),
            credentials=credentials, check_head=lambda: ctx.git.get_head_sha(ctx.integration_dir),
        )
    except McpOperationError as exc:
        result = GateResult("external_refresh", str(exc))
    if result.state in {"ready", "preview", "rework"}:
        if result.state != "rework" and (manifest.entries or result.plans):
            ctx.upsert_step(step, ctx.run.current_stage, status="COMPLETED", commit_sha=head)
        return result
    ctx.pause_hitl(step, [], result.message, extra={
        "kind": result.state, "approval_digest": result.digest,
        "plan_record_ids": [row["plan_record_id"] for row in result.plans],
        "head_sha": head,
    })


async def check_external_evidence(ctx: StageContext, step: str) -> None:
    if not ctx.config.external_resources.resources or ctx.run.entry_mode == "verify":
        return
    drift = await _gate(ctx).observe(ctx.run.run_id, owner_id(ctx), step)
    if drift:
        observed = [item.model_dump(mode="json") for item in drift]
        ctx.event_log.append("external.drift", step_key=step, payload={"observations": observed})
        ctx.pause_hitl(step, [], "Test environment evidence is stale", extra={
            "kind": "external_drift", "external_drift": observed,
        })


async def verify_external_contract(ctx: StageContext) -> None:
    if ctx.run.entry_mode == "verify":
        return
    if not ctx.config.external_resources.resources:
        if any(row["status"] == "APPLIED" for row in ExternalStore(ctx.store.db_path).executions(ctx.run.run_id)):
            ctx.escalate("S3-ExternalChangeGate", "ESCALATED_CHECK_FAILED", "Restore the policy for previously applied external changes")
        return
    try:
        manifest = candidate_manifest(ctx)
    except ManifestError as exc:
        ctx.escalate("S3-ExternalChangeGate", "ESCALATED_CHECK_FAILED", str(exc))
    gate = _gate(ctx)
    rows = gate.journal.executions(ctx.run.run_id)
    active = [row for row in rows if row["status"] == "APPLIED"]
    test_groups = manifest.groups("test")
    if {row["resource_id"] for row in active if row["manifest_digest"] == manifest.digest} != test_groups.keys() or any(
        row["manifest_digest"] != manifest.digest for row in active
    ):
        diff = ctx.git.unified_diff(ctx.run.base_commit_sha, "HEAD", ctx.integration_dir, context=0)
        scope = run_scope_guard(manifest.files, ctx.config.project.protected_paths, ctx.run.run_slug, allow_spec_edit=False)
        secrets = run_diff_secret_scan(diff)
        if not scope.passed or not secrets.passed:
            ctx.escalate("S3-ExternalChangeGate", "ESCALATED_CHECK_FAILED", "\n".join(scope.errors + secrets.errors))
        for name in ("build", "lint", "offline_test"):
            argv = getattr(ctx.config.project, name)
            if argv and not (await ctx.cmd_runner.run_check(name, argv, cwd=ctx.integration_dir)).passed:
                ctx.escalate("S3-ExternalChangeGate", "ESCALATED_CHECK_FAILED", f"Offline {name} failed before external changes")
        result = await ensure_test_changes(ctx, manifest)
        if result.state == "rework":
            from agentforge.stages.context import CrossStageRollbackSignal

            raise CrossStageRollbackSignal("stage2", result.message)
        # Newly applied input invalidates any pending final approval of the old evidence.
        ctx.extra_state.pop("final_approved", None)
    for name in test_groups:
        resource = gate.resources[name]
        if not gate.leases.check(resource, owner_id(ctx)):
            try:
                await gate.leases.acquire(
                    gate.client, resource, owner_id(ctx), ctx.run.run_id,
                    ephemeral=ctx.extra_state.get("external_credentials", {}).get(name),
                )
            except McpOperationError as exc:
                ctx.pause_hitl("S3-ExternalChangeGate", [], str(exc), extra={"kind": "external_refresh"})
    await check_external_evidence(ctx, "S3-ExternalChangeGate")
