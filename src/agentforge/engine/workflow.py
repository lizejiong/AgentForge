"""WorkflowEngine: state machine driving Stage 1 -> Stage 2 -> Stage 3, rollbacks, circuit breaking, and resume."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Callable

from agentforge.adapters.base import AgentAdapter
from agentforge.adapters.runner import InvocationRunner, get_adapter
from agentforge.config.build_profile import FrozenBuild
from agentforge.config.external import ProjectExternalGovernanceConfig
from agentforge.config.loader import build_role_resolver, load_config
from agentforge.config.roles import RoleResolver
from agentforge.config.schema import AgentForgeConfig
from agentforge.config.toolchains import async_tool_scope
from agentforge.kernel.artifacts import ArtifactManager
from agentforge.kernel.command_runner import CommandRunner
from agentforge.kernel.concurrency import get_resource_limiter
from agentforge.kernel.external_store import ExternalStore
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.lock import RunLock, RunLockBusyError, inspect_run_lock
from agentforge.kernel.reconciler import Reconciler
from agentforge.kernel.store import EventLog, RunRecord, StateStore
from agentforge.reviews.report import source_revision
from agentforge.reviews.versions import ConfigurationSnapshot, ReviewDatabase
from agentforge.stages._external import make_gate
from agentforge.stages.context import CrossStageRollbackSignal, StageContext, StagePauseSignal
from agentforge.stages.stage2 import run_stage2
from agentforge.stages.stage3 import run_stage3


def planned_stages(entry_mode: str, include_stage3: bool) -> list[str]:
    if entry_mode == "verify":
        return ["stage3"]
    return ["stage2", "stage3"] if include_stage3 else ["stage2"]


class WorkflowEngine:
    """Executes or resumes a single WorkflowRun under an exclusive POSIX RunLock."""

    def __init__(
        self,
        repo_root: Path,
        store: StateStore,
        config: AgentForgeConfig | None = None,
        adapter_factory: Callable[[str], AgentAdapter] = get_adapter,
        surface: str = "cli",
        post_merge_commit_hook: Callable[[str, str], None] | None = None,
        external_policy_loader: Callable[[Path, str], ProjectExternalGovernanceConfig] | None = None,
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.store = store
        self._explicit_config = config
        self.config = config or load_config(self.repo_root)
        self.git = GitManager(self.repo_root)
        self.adapter_factory = adapter_factory
        self.surface = surface
        self.post_merge_commit_hook = post_merge_commit_hook
        self.external_policy_loader = external_policy_loader

    @property
    def state_root(self) -> Path:
        return self.repo_root / ".agentforge" / "state"

    def run_state_dir(self, run_slug: str) -> Path:
        return self.state_root / "runs" / run_slug

    def run_lock_file(self, run_slug: str) -> Path:
        return self.run_state_dir(run_slug) / "run.lock"

    def event_log_path(self, run_slug: str) -> Path:
        return self.run_state_dir(run_slug) / "events.jsonl"

    def _meta_path(self, run_slug: str) -> Path:
        return self.run_state_dir(run_slug) / "run_meta.json"

    def save_run_meta(self, run_slug: str, meta: dict[str, Any]) -> None:
        p = self._meta_path(run_slug)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    def load_run_meta(self, run_slug: str) -> dict[str, Any]:
        p = self._meta_path(run_slug)
        if not p.is_file():
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def review_snapshot_path(self, run_slug: str) -> Path:
        return self.run_state_dir(run_slug) / "configuration_snapshot.json"

    def _freeze_review_configuration(self, run: RunRecord, resolver: RoleResolver) -> ConfigurationSnapshot:
        path = self.review_snapshot_path(run.run_slug)
        if path.is_file():
            return ConfigurationSnapshot.model_validate_json(path.read_bytes())
        database = ReviewDatabase()
        database.migrate(resolver, run.project_id)
        snapshot = database.snapshot(resolver, run.project_id)
        revision_path = self.run_state_dir(run.run_slug) / "source_revision.txt"
        revision_path.write_text(source_revision() or "", encoding="utf-8")
        with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            try:
                handle.write(snapshot.model_dump_json().encode())
                handle.close()
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)
        return snapshot

    async def execute_run(
        self,
        run_id: str,
        extra_state: dict[str, Any] | None = None,
        proceed_from_hitl: bool = False,
    ) -> RunRecord:
        """Acquire global run slot and exclusive RunLock, reconcile state, and drive the pipeline."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")

        insp = inspect_run_lock(self.run_lock_file(run.run_slug), self.store, run_id)
        if insp.locked:
            raise RunLockBusyError(
                run_id=run_id, owner_pid=insp.owner_pid, possibly_stuck=insp.possibly_stuck
            )

        event_log = EventLog(self.event_log_path(run.run_slug), run_id=run_id)
        raw = self.load_run_meta(run.run_slug).get("frozen_build")
        build = FrozenBuild.model_validate(raw) if raw else None
        async with get_resource_limiter().run_slot(event_log=event_log), async_tool_scope(
            build.tools if build else {}, build.versions if build else {},
        ):
            return await self._execute_run_locked(
                run_id,
                event_log=event_log,
                extra_state=extra_state,
                proceed_from_hitl=proceed_from_hitl,
            )

    async def _execute_run_locked(
        self,
        run_id: str,
        *,
        event_log: EventLog,
        extra_state: dict[str, Any] | None = None,
        proceed_from_hitl: bool = False,
    ) -> RunRecord:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")

        lock = RunLock(
            lock_file=self.run_lock_file(run.run_slug),
            store=self.store,
            run_id=run_id,
            surface=self.surface,
        )
        residual = lock.acquire()
        lock.start_heartbeat()

        try:
            # 1. Clean up any residual PGIDs left by a previously crashed executor (verifying PID start_time!)
            if residual:
                all_clean, still_active = await lock.cleanup_residual_pgids()
                if not all_clean:
                    msg = f"Residual processes still occupy worktrees: {[p.model_dump() for p in still_active]}"
                    run = self.store.update_run(
                        run_id,
                        status="CANCEL_PENDING_CLEANUP",
                        pause_reason="CANCEL_PENDING_CLEANUP",
                        pause_context={"message": msg, "remaining_pgids": [p.model_dump() for p in still_active]},
                    )
                    event_log.append("run.cancel_pending_cleanup", payload={"remaining": [p.model_dump() for p in still_active]})
                    return run

            run = self.store.get_run(run_id) or run
            meta = self.load_run_meta(run.run_slug)
            role_resolver = self._role_resolver(meta)
            extra = dict(extra_state or {})
            credentials = extra.get("external_credentials", {})
            active_external = ExternalStore(self.store.db_path).executions(run_id)
            if any(row["pending_apply_id"] or row["status"] == "ROLLING_BACK" for row in active_external):
                gate = make_gate(self.store, role_resolver.config, event_log, meta.get("external_hub_root"))
                blocked = await gate.reconciler.reconcile_pending(run_id, credentials)
                if blocked:
                    return self._pause_external(run, event_log, "external_reconcile_auth", blocked)
            if run.cancel_requested_at is not None and run.status not in ("CANCELED", "COMPLETED"):
                return await self._finalize_cancel(run, lock, event_log, credentials=credentials)

            # 3. Run pause-reason-routed Git Reconciler (when resuming or non-INIT)
            if run.status != "INIT" and not proceed_from_hitl:
                reconciler = Reconciler(self.store, self.git, event_log=event_log)
                rec_report = reconciler.reconcile(run)
                if rec_report.action == "await_hitl_approval":
                    return self.store.get_run(run_id) or run
                if rec_report.action in (
                    "pause_uncommitted_manual_edits",
                    "pause_upstream_tampered",
                    "pause_history_mismatch",
                ):
                    ctx_upd = dict(run.pause_context)
                    ctx_upd["reconcile_message"] = rec_report.message
                    run = self.store.update_run(run_id, pause_context=ctx_upd)
                    return run
                if rec_report.action == "reverify_manual_rescue":
                    extra["is_manual_reverify"] = True
                    extra["reverify_step_key"] = rec_report.reverify_step_key
                elif rec_report.action == "reverify_conflict_resolved":
                    extra["reverify_conflict_task_id"] = rec_report.conflict_task_id
            elif proceed_from_hitl:
                # Even on HITL approve/reject, still verify frozen upstream manifests are untouched
                reconciler = Reconciler(self.store, self.git, event_log=event_log)
                integ_dir = self.git.integration_dir(run.run_slug)
                tampered = reconciler.verify_frozen_manifests(run, integ_dir)
                if tampered:
                    return self.store.update_run(
                        run_id,
                        status="ESCALATED",
                        pause_reason="ESCALATED_OTHER",
                        pause_context={"message": f"Frozen upstream artifacts tampered: {tampered}"},
                    )

            # 4. Transition to RUNNING
            run = self.store.update_run(run_id, status="RUNNING", pause_reason=None)
            integ_dir = self.git.integration_dir(run.run_slug)
            if not integ_dir.exists():
                self.git.create_integration_worktree(
                    run.run_slug,
                    run.base_commit_sha,
                    bootstrap=role_resolver.config.project.worktree_bootstrap,
                )
            else:
                self.git.ensure_worktree_bootstrap(integ_dir, role_resolver.config.project.worktree_bootstrap)

            frozen_configuration = self._freeze_review_configuration(run, role_resolver)
            role_resolver = frozen_configuration.apply(role_resolver)
            effective_config = role_resolver.config
            # Snapshot the same resolved roles used by stage invocations.
            snap_path = self.run_state_dir(run.run_slug) / "role_snapshot.json"
            if not snap_path.is_file():
                snap_path.parent.mkdir(parents=True, exist_ok=True)
                snap_path.write_text(
                    json.dumps(role_resolver.build_snapshot(load_skills=True), ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

            artifacts = ArtifactManager(integ_dir, run.run_slug)
            runner = InvocationRunner(
                store=self.store,
                state_root=self.state_root,
                run_slug=run.run_slug,
                event_log=event_log,
                run_lock=lock,
            )
            cmd_runner = CommandRunner(timeout_sec=effective_config.guardrails.command_timeout_sec)

            ctx = StageContext(
                run=run,
                repo_root=self.repo_root,
                integration_dir=integ_dir,
                config=effective_config,
                store=self.store,
                git=self.git,
                artifacts=artifacts,
                runner=runner,
                cmd_runner=cmd_runner,
                event_log=event_log,
                run_lock=lock,
                adapter_factory=self.adapter_factory,
                role_resolver=role_resolver,
                review_configuration=frozen_configuration,
                requirement_text=str(meta.get("requirement_text", "")),
                manual_spec_text=str(meta.get("manual_spec_text", "")),
                reference_paths=meta.get("reference_paths", {}),
                image_paths=[str(p) for p in meta.get("image_paths", [])],
                post_merge_commit_hook=self.post_merge_commit_hook,
                extra_state={
                    **{key: meta[key] for key in (
                        "external_hub_root", "external_req_ids", "external_ac_ids",
                        "requirement_id", "requirement_revision", "include_stage3",
                    ) if key in meta},
                    **extra,
                },
            )

            # 5. Drive stage loop with cross-stage rollback support
            return await self._drive_stages(ctx, meta, lock, event_log)

        finally:
            lock.release(keep_record_if_residual=True)

    def _role_resolver(self, meta: dict[str, Any]) -> RoleResolver:
        external = meta.get("external_resources")
        governance = ProjectExternalGovernanceConfig.model_validate(external) if external is not None else None
        if meta.get("external_hub_root") and meta.get("requirement_id") and governance and governance.resources:
            if self.external_policy_loader is None:
                raise ValueError("The requirement's current external policy is unavailable")
            governance = self.external_policy_loader(Path(meta["external_hub_root"]), meta["requirement_id"])
            if not governance.resources:
                raise ValueError("The project revoked its external resource bindings")
        resolver = build_role_resolver(
            self.repo_root,
            project_agent_override=meta.get("project_agent_override"),
            config_override=self._explicit_config,
            external_resources=governance,
        )

        if raw := meta.get("frozen_build"):
            resolver.config = resolver.config.model_copy(update={"project": FrozenBuild.model_validate(raw).project})
        return resolver

    def _pause_external(self, run: RunRecord, events: EventLog, kind: str, blocked: list[str]) -> RunRecord:
        context = {"kind": kind, "message": "External changes require recovery", "resources": blocked}
        events.append("external.recovery_paused", payload=context)
        return self.store.update_run(run.run_id, status="PAUSED_HITL", pause_reason="HITL_APPROVAL", pause_context=context)

    async def _drive_stages(
        self,
        ctx: StageContext,
        meta: dict[str, Any],
        lock: RunLock,
        event_log: EventLog,
    ) -> RunRecord:
        stages = planned_stages(ctx.run.entry_mode, bool(meta.get("include_stage3", True)))

        # Resume from current_stage if already inside pipeline
        if ctx.run.current_stage in stages:
            idx = stages.index(ctx.run.current_stage)
        else:
            idx = 0

        while idx < len(stages):
            stage_name = stages[idx]
            try:
                if stage_name == "stage2":
                    await run_stage2(ctx)
                elif stage_name == "stage3":
                    await run_stage3(ctx)
                idx += 1
            except CrossStageRollbackSignal as rb:
                new_rollbacks = ctx.run.cross_stage_rollbacks + 1
                if new_rollbacks > ctx.config.guardrails.max_cross_stage_rollbacks:
                    ctx.run = self.store.update_run(
                        ctx.run.run_id,
                        status="ESCALATED",
                        pause_reason="ESCALATED_CHECK_FAILED",
                        pause_context={
                            "message": f"Cross-stage rollback cap ({ctx.config.guardrails.max_cross_stage_rollbacks}) exceeded: {rb.reason}",
                            "rollback_target": rb.target_stage,
                        },
                        paused_head_sha=self.git.get_head_sha(ctx.integration_dir),
                    )
                    event_log.append(
                        "run.rollback_cap_exceeded",
                        payload={"rollbacks": new_rollbacks, "reason": rb.reason},
                    )
                    return ctx.run

                if ctx.config.external_resources.resources:
                    gate = make_gate(self.store, ctx.config, event_log, meta.get("external_hub_root"))
                    blocked = await gate.reconciler.compensate(ctx.run.run_id, ctx.extra_state.get("external_credentials", {}))
                    if blocked:
                        return self._pause_external(ctx.run, event_log, "external_rollback_blocked", blocked)

                new_cycle = ctx.run.current_cycle + 1
                ctx.run = self.store.update_run(
                    ctx.run.run_id,
                    current_cycle=new_cycle,
                    current_stage=rb.target_stage,
                    cross_stage_rollbacks=new_rollbacks,
                    verified_commit_sha=None,
                )
                if rb.target_stage == "stage2":
                    ctx.extra_state["plan_reject_feedback"] = f"跨阶段回退原因：{rb.reason}"
                event_log.append(
                    "run.cross_stage_rollback",
                    payload={
                        "target_stage": rb.target_stage,
                        "new_cycle": new_cycle,
                        "rollbacks": new_rollbacks,
                        "reason": rb.reason,
                    },
                )
                if rb.target_stage in stages:
                    idx = stages.index(rb.target_stage)
                else:
                    idx = 0
            except StagePauseSignal as pause:
                if pause.status in ("CANCELING", "CANCELED"):
                    return await self._finalize_cancel(
                        ctx.refresh_run(), lock, event_log, credentials=ctx.extra_state.get("external_credentials", {}),
                    )
                return self.store.get_run(ctx.run.run_id) or ctx.run

        # Standalone evidence is complete; requirement-owned leases must survive
        # child completion until the requirement itself is accepted or canceled.
        if not ctx.extra_state.get("requirement_id") and ctx.config.external_resources.resources:
            gate = make_gate(self.store, ctx.config, event_log, ctx.extra_state.get("external_hub_root"))
            credentials = ctx.extra_state.get("external_credentials", {})
            for resource in ctx.config.external_resources.resources.values():
                try:
                    await gate.leases.release(
                        gate.client, resource, ctx.run.run_id,
                        ephemeral=credentials.get(resource.resource_id),
                    )
                except RuntimeError:
                    event_log.append("external.lease_release_pending", payload={"resource_id": resource.resource_id})

        # All stages finished!
        final_run = self.store.update_run(
            ctx.run.run_id,
            status="COMPLETED",
            pause_reason=None,
            pause_context={},
            current_step="completed",
        )
        event_log.append("run.completed", payload={"integration_branch": final_run.integration_branch})
        return final_run

    async def _finalize_cancel(
        self,
        run: RunRecord,
        lock: RunLock,
        event_log: EventLog,
        *,
        credentials: dict[str, dict[str, str]] | None = None,
    ) -> RunRecord:
        self.store.update_run(run.run_id, status="CANCELING")
        all_clean, remaining = await lock.cleanup_residual_pgids()
        if not all_clean:
            msg = "任务已停止调度，进程清理待确认"
            updated = self.store.update_run(
                run.run_id,
                status="CANCEL_PENDING_CLEANUP",
                pause_reason="CANCEL_PENDING_CLEANUP",
                pause_context={
                    "message": msg,
                    "remaining_pgids": [p.model_dump() for p in remaining],
                },
            )
            event_log.append("run.cancel_pending_cleanup", payload={"message": msg, "remaining": [p.model_dump() for p in remaining]})
            return updated

        if ExternalStore(self.store.db_path).executions(run.run_id):
            meta = self.load_run_meta(run.run_slug)
            cfg = self._role_resolver(meta).config
            gate = make_gate(self.store, cfg, event_log, meta.get("external_hub_root"))
            blocked = await gate.reconciler.compensate(run.run_id, credentials or {})
            if blocked:
                return self._pause_external(run, event_log, "external_rollback_blocked", blocked)
            if not meta.get("requirement_id"):
                for resource in cfg.external_resources.resources.values():
                    try:
                        await gate.leases.release(gate.client, resource, run.run_id)
                    except RuntimeError:
                        event_log.append("external.lease_release_pending", payload={"resource_id": resource.resource_id})

        # Clean up temporary task/ro worktrees (preserve integration branch/worktree for inspection unless clean)
        wt_base = self.git.worktrees_base(run.run_slug)
        if wt_base.is_dir():
            frozen = self.load_run_meta(run.run_slug).get("frozen_build")
            project = FrozenBuild.model_validate(frozen).project if frozen else self.config.project
            for child in wt_base.iterdir():
                if child.name == "integration":
                    continue
                ok = self.git.remove_worktree(
                    child,
                    symlinks=project.worktree_bootstrap.symlinks,
                    check_occupancy=True,
                )
                if not ok:
                    msg = f"任务已停止调度，进程清理待确认（目录仍被进程占用：{child.name}）"
                    updated = self.store.update_run(
                        run.run_id,
                        status="CANCEL_PENDING_CLEANUP",
                        pause_reason="CANCEL_PENDING_CLEANUP",
                        pause_context={"message": msg, "occupied_worktree": child.name},
                    )
                    event_log.append("run.cancel_pending_cleanup", payload={"message": msg, "occupied": child.name})
                    return updated

        updated = self.store.update_run(
            run.run_id,
            status="CANCELED",
            pause_reason=None,
            pause_context={"message": "Run canceled and cleaned up."},
        )
        event_log.append("run.canceled", payload={"run_id": run.run_id})
        return updated
