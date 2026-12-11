"""StageContext and shared read-only / structured self-heal invocation helpers."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, TypeVar

from pydantic import BaseModel, ValidationError

from agentforge.adapters.base import (
    AdapterCapabilityError,
    AgentAdapter,
    ExitReason,
    InvocationResult,
    ReadOnlyCapabilityError,
    TaskDelegation,
)
from agentforge.adapters.runner import InvocationRunner, get_adapter
from agentforge.config.roles import ResolvedRole, RoleResolutionError, RoleResolver
from agentforge.config.schema import AgentForgeConfig, RoleName
from agentforge.config.skills import SkillLoadError
from agentforge.contracts.base import to_strict_json_schema
from agentforge.kernel.artifacts import ArtifactManager
from agentforge.kernel.command_runner import CommandRunner
from agentforge.kernel.error_signature import compute_error_signature, update_error_repeat
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.lock import RunLock
from agentforge.kernel.store import EventLog, RunRecord, StateStore, StepStateRecord, utc_now_iso
from agentforge.prompts.assembler import AssembledPrompt, extract_json_block
from agentforge.prompts.guidance import GUIDANCE
from agentforge.reviews.versions import ConfigurationSnapshot

T = TypeVar("T", bound=BaseModel)


class StagePauseSignal(Exception):
    """Control-flow signal indicating the run has paused (PAUSED_HITL, ESCALATED, CANCELING, etc.)."""

    def __init__(self, status: str, reason: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message


class CrossStageRollbackSignal(Exception):
    """Control-flow signal requesting a cross-stage rollback (e.g. Stage 3 -> Stage 2)."""

    def __init__(self, target_stage: str, reason: str) -> None:
        super().__init__(reason)
        self.target_stage = target_stage
        self.reason = reason


@dataclass
class StageContext:
    run: RunRecord
    repo_root: Path
    integration_dir: Path
    config: AgentForgeConfig
    store: StateStore
    git: GitManager
    artifacts: ArtifactManager
    runner: InvocationRunner
    cmd_runner: CommandRunner
    event_log: EventLog
    run_lock: RunLock | None = None
    adapter_factory: Callable[[str], AgentAdapter] = get_adapter
    role_resolver: RoleResolver | None = None
    review_configuration: ConfigurationSnapshot | None = None
    skip_plan_approval: bool = False
    requirement_text: str = ""
    manual_spec_text: str = ""
    reference_paths: dict[str, str] = field(default_factory=dict)
    image_paths: list[str] = field(default_factory=list)
    ro_seq: int = 0
    post_merge_commit_hook: Callable[[str, str], None] | None = None
    extra_state: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.role_resolver is None:
            self.role_resolver = RoleResolver(self.config, repo_root=self.repo_root)

    def refresh_run(self) -> RunRecord:
        latest = self.store.get_run(self.run.run_id)
        if latest is not None:
            self.run = latest
        return self.run

    def check_cancel(self) -> None:
        self.refresh_run()
        if self.run.cancel_requested_at is not None:
            raise StagePauseSignal("CANCELING", "USER_CANCELED", "Run cancellation requested by user.")

    def next_ro_seq(self) -> int:
        self.ro_seq += 1
        return self.ro_seq

    def resolve_role(self, role: RoleName) -> tuple[AgentAdapter, ResolvedRole]:
        assert self.role_resolver is not None
        resolved = self.role_resolver.resolve(role)
        if self.review_configuration is not None:
            entry = self.review_configuration.values.get(f"roles.{role}.rules")
            rules = entry.value if entry else resolved.rules
            role_cfg = self.role_resolver.config.agent.roles.get(role)
            resolved = replace(
                resolved, rules=tuple(rules), prompt_text=self.review_configuration.role_prompts.get(role, resolved.prompt_text),
                timeout_sec=(role_cfg.timeout_sec if role_cfg and role_cfg.timeout_sec is not None
                             else self.config.guardrails.step_timeout_sec),
                max_budget_usd=(role_cfg.max_budget_usd if role_cfg and role_cfg.max_budget_usd is not None
                                else self.config.guardrails.max_budget_usd),
            )
        adapter = self.adapter_factory(resolved.cli)
        return adapter, resolved

    def render_prompt(self, assembled: AssembledPrompt) -> str:
        key = assembled.prompt_id
        if self.review_configuration is not None and key in GUIDANCE:
            guidance = self.review_configuration.values.get(f"prompts.{key}")
            if guidance:
                assembled = replace(assembled, protocol_block=assembled.protocol_block.replace(GUIDANCE[key], guidance.value, 1))
        return assembled.render()

    def check_session_resume(
        self,
        step_key: str,
        resolved_role: ResolvedRole,
        candidate_session_id: str | None,
    ) -> tuple[str | None, bool]:
        """Verify candidate_session_id matches resolved_role.session_fingerprint; downgrade to new session on drift."""
        if not candidate_session_id:
            return None, False
        existing = self.store.get_step(self.run.run_id, self.run.current_cycle, step_key)
        prev_fp = existing.session_fingerprint if existing else None
        curr_fp = resolved_role.session_fingerprint
        if prev_fp and prev_fp != curr_fp:
            self.event_log.append(
                "invocation.session_downgraded",
                step_key=step_key,
                payload={
                    "role_name": resolved_role.role_name,
                    "old_fingerprint": prev_fp,
                    "new_fingerprint": curr_fp,
                    "reason": "role_config_changed",
                },
            )
            return None, True
        return candidate_session_id, False

    def build_write_delegation(
        self,
        *,
        resolved_role: ResolvedRole,
        step_key: str,
        objective: str,
        assembled: AssembledPrompt,
        workspace_path: Path,
        workspace_commit_sha: str,
        task_id: str | None = None,
        session_id_to_resume: str | None = None,
        attempt: int = 1,
        trigger_reason: str = "initial",
        include_references: bool = True,
    ) -> TaskDelegation:
        effective_sid, _ = self.check_session_resume(step_key, resolved_role, session_id_to_resume)
        ro_dirs: list[Path] = [Path(p) for p in self.reference_paths.values()] if include_references else []
        for skill_dir in resolved_role.read_only_skill_dirs:
            if skill_dir not in ro_dirs:
                ro_dirs.append(skill_dir)
        imgs = [Path(p) for p in self.image_paths if Path(p).is_file()] if include_references else []
        return TaskDelegation(
            run_id=self.run.run_id,
            cycle=self.run.current_cycle,
            step_key=step_key,
            task_id=task_id,
            mode="workspace_write",
            objective=objective,
            prompt=self.render_prompt(assembled),
            workspace_path=workspace_path,
            workspace_commit_sha=workspace_commit_sha,
            output_dir=workspace_path,
            role_name=resolved_role.role_name,
            prompt_id=assembled.prompt_id,
            attempt=attempt,
            trigger_reason=trigger_reason,
            model=resolved_role.model,
            reasoning_effort=resolved_role.reasoning_effort,
            skills_used=[s.name for s in resolved_role.skills],
            allowed_mcps=list(resolved_role.mcps),
            read_only_dirs=ro_dirs,
            image_paths=imgs,
            session_id_to_resume=effective_sid,
            timeout_sec=resolved_role.timeout_sec,
            max_budget_usd=resolved_role.max_budget_usd,
        )

    def pause_hitl(
        self,
        step_key: str,
        draft_paths: list[str],
        message: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        ctx = {"step_key": step_key, "draft_paths": draft_paths, "message": message}
        if extra:
            ctx.update(extra)
        self.run = self.store.update_run(
            self.run.run_id,
            status="PAUSED_HITL",
            pause_reason="HITL_APPROVAL",
            pause_context=ctx,
            current_step=step_key,
        )
        self.event_log.append("run.paused_hitl", payload=ctx, step_key=step_key)
        raise StagePauseSignal("PAUSED_HITL", "HITL_APPROVAL", message)

    def escalate(
        self,
        step_key: str,
        pause_reason: str,
        message: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        head_sha = self.git.get_head_sha(self.integration_dir)
        ctx = {"failed_step_key": step_key, "message": message}
        if extra:
            ctx.update(extra)
        self.run = self.store.update_run(
            self.run.run_id,
            status="ESCALATED",
            pause_reason=pause_reason,
            pause_context=ctx,
            current_step=step_key,
            paused_head_sha=head_sha,
        )
        self.event_log.append("run.escalated", payload={"reason": pause_reason, **ctx}, step_key=step_key)
        raise StagePauseSignal("ESCALATED", pause_reason, message)

    def upsert_step(
        self,
        step_key: str,
        stage: str,
        status: str,
        **kwargs: Any,
    ) -> StepStateRecord:
        existing = self.store.get_step(self.run.run_id, self.run.current_cycle, step_key)
        now = utc_now_iso()
        if existing is None:
            rec = StepStateRecord(
                run_id=self.run.run_id,
                cycle=self.run.current_cycle,
                step_key=step_key,
                stage=stage,
                status=status,
                updated_at=now,
                **kwargs,
            )
        else:
            rec = existing.model_copy(update={"status": status, "stage": stage, "updated_at": now, **kwargs})
        self.store.upsert_step(rec)
        if existing is None or (rec.status, rec.attempt) != (existing.status, existing.attempt):
            self.event_log.append(
                "step.updated",
                step_key=step_key,
                payload={"stage": stage, "cycle": rec.cycle, "status": rec.status, "attempt": rec.attempt},
            )
        return rec

    def record_step_error(
        self,
        step_key: str,
        stage: str,
        error_text: str,
        category: str,
    ) -> tuple[StepStateRecord, bool]:
        """Track error signature and return (step_record, circuit_tripped)."""
        sig = compute_error_signature(error_text, category=category)
        existing = self.store.get_step(self.run.run_id, self.run.current_cycle, step_key)
        prev_sig = existing.last_error_sig if existing else None
        prev_cnt = existing.same_error_count if existing else 0
        new_cnt, tripped = update_error_repeat(
            prev_sig,
            prev_cnt,
            sig,
            threshold=self.config.guardrails.max_same_error_repeats,
        )
        self.event_log.append("step.error", step_key=step_key, payload={
            "cycle": self.run.current_cycle, "category": category, "message": error_text[:800],
            "repeated": new_cnt,
        })
        attempt = (existing.attempt + 1) if existing else 1
        rec = self.upsert_step(
            step_key,
            stage,
            status="FAILED" if tripped else "RUNNING",
            attempt=attempt,
            last_error_sig=sig,
            same_error_count=new_cnt,
        )
        return rec, tripped


async def invoke_readonly_isolated(
    ctx: StageContext,
    role: RoleName,
    step_key: str,
    stage: str,
    objective: str,
    assembled: AssembledPrompt,
    output_model: type[BaseModel] | None = None,
    session_id_to_resume: str | None = None,
    allow_main_repo_change: bool = False,
    attempt: int = 1,
    trigger_reason: str = "initial",
    resolved_pair: tuple[AgentAdapter, ResolvedRole] | None = None,
) -> InvocationResult:
    """Execute a read-only agent step in a disposable detached worktree with 2-layer verification (TD §5.2)."""
    ctx.check_cancel()
    try:
        adapter, resolved_role = resolved_pair or ctx.resolve_role(role)
    except (RoleResolutionError, SkillLoadError, ValueError) as exc:
        ctx.escalate(step_key, "ESCALATED_OTHER", str(exc))
        raise  # unreachable

    integ_head = ctx.git.get_head_sha(ctx.integration_dir)
    ro_wt = ctx.git.create_readonly_worktree(ctx.run.run_slug, step_key, ctx.next_ro_seq(), integ_head)
    before_snap = ctx.git.capture_main_repo_snapshot(ctx.run.orig_branch)

    output_dir = (
        ctx.repo_root / ".agentforge" / "state" / "runs" / ctx.run.run_slug / "tmp_out" / step_key.replace(":", "_")
    )
    output_dir.mkdir(parents=True, exist_ok=True)

    effective_sid, _ = ctx.check_session_resume(step_key, resolved_role, session_id_to_resume)

    read_only_dirs: list[Path] = [Path(p) for p in ctx.reference_paths.values()]
    for skill_dir in resolved_role.read_only_skill_dirs:
        if skill_dir not in read_only_dirs:
            read_only_dirs.append(skill_dir)

    schema = to_strict_json_schema(output_model) if output_model is not None else None
    delegation = TaskDelegation(
        run_id=ctx.run.run_id,
        cycle=ctx.run.current_cycle,
        step_key=step_key,
        mode="read_only",
        objective=objective,
        prompt=ctx.render_prompt(assembled),
        workspace_path=ro_wt,
        workspace_commit_sha=integ_head,
        output_dir=output_dir,
        role_name=resolved_role.role_name,
        prompt_id=assembled.prompt_id,
        attempt=attempt,
        trigger_reason=trigger_reason,
        model=resolved_role.model,
        reasoning_effort=resolved_role.reasoning_effort,
        skills_used=[s.name for s in resolved_role.skills],
        allowed_mcps=list(resolved_role.mcps),
        read_only_dirs=read_only_dirs,
        image_paths=[Path(p) for p in ctx.image_paths if Path(p).is_file()],
        session_id_to_resume=effective_sid,
        output_schema=schema,
        timeout_sec=resolved_role.timeout_sec,
        max_budget_usd=resolved_role.max_budget_usd,
    )

    def _on_sid(sid: str) -> None:
        ctx.upsert_step(
            step_key,
            stage,
            status="RUNNING",
            session_id=sid,
            session_fingerprint=resolved_role.session_fingerprint,
        )

    try:
        res = await ctx.runner.invoke(adapter, delegation, on_session_id=_on_sid)
    except (ReadOnlyCapabilityError, AdapterCapabilityError) as exc:
        ctx.git.remove_worktree(ro_wt, check_occupancy=False)
        ctx.escalate(step_key, "ESCALATED_OTHER", str(exc))
        raise  # unreachable

    check = ctx.git.verify_readonly_and_cleanup(
        ro_worktree=ro_wt,
        expected_ro_head=integ_head,
        integration_dir=ctx.integration_dir,
        expected_integration_head=integ_head,
        before_snapshot=before_snap,
    )

    if not check.layer1_ok:
        ctx.escalate(
            step_key,
            "ESCALATED_OTHER",
            f"READONLY_VIOLATION_DETECTED: temp worktree clean={check.temp_worktree_clean} "
            f"(dirty={check.temp_dirty_files}), temp_head_ok={check.temp_head_unchanged}, "
            f"integration_head_ok={check.integration_head_unchanged}",
            extra={"code": "READONLY_VIOLATION_DETECTED", "dirty_files": check.temp_dirty_files},
        )

    if not check.layer2_ok and not allow_main_repo_change:
        ctx.escalate(
            step_key,
            "ESCALATED_OTHER",
            f"Main repository or original branch changed during read-only step '{step_key}': "
            f"files={check.main_repo_changes}, orig_branch_changed={check.orig_branch_changed}. "
            "Confirm if these are your own edits and resume.",
            extra={
                "code": "MAIN_REPO_CHANGED_DURING_READONLY",
                "main_repo_changes": check.main_repo_changes,
                "orig_branch_changed": check.orig_branch_changed,
            },
        )

    if res.record.exit_reason == ExitReason.CANCELED:
        if not res.cleanup_confirmed:
            ctx.run = ctx.store.update_run(
                ctx.run.run_id,
                status="CANCEL_PENDING_CLEANUP",
                pause_context={"remaining_pids": res.remaining_dir_pids},
            )
            raise StagePauseSignal(
                "CANCEL_PENDING_CLEANUP",
                "CANCEL_PENDING_CLEANUP",
                "任务已停止调度，进程清理待确认",
            )
        raise StagePauseSignal("CANCELED", "USER_CANCELED", "Run canceled.")

    return res


async def invoke_structured_with_self_heal(
    ctx: StageContext,
    role: RoleName,
    step_key: str,
    stage: str,
    objective: str,
    assembled: AssembledPrompt,
    payload_model: type[T],
    session_id: str | None = None,
    allow_main_repo_change: bool = False,
    trigger_reason: str = "initial",
    resolved_pair: tuple[AgentAdapter, ResolvedRole] | None = None,
) -> tuple[T, InvocationResult]:
    """Run a read-only structured output step with schema validation and self-heal (max 2 retries)."""
    max_retries = ctx.config.guardrails.max_schema_self_heal
    current_assembled = assembled
    current_sid = session_id

    for attempt_idx in range(max_retries + 1):
        current_trigger = trigger_reason if attempt_idx == 0 else "schema_retry"
        res = await invoke_readonly_isolated(
            ctx=ctx,
            role=role,
            step_key=step_key,
            stage=stage,
            objective=objective,
            assembled=current_assembled,
            output_model=payload_model,
            session_id_to_resume=current_sid,
            allow_main_repo_change=allow_main_repo_change,
            attempt=attempt_idx + 1,
            trigger_reason=current_trigger,
            resolved_pair=resolved_pair,
        )
        current_sid = res.record.session_id or current_sid
        if res.record.exit_reason != ExitReason.SUCCEEDED:
            err_msg = res.record.error_summary or f"Agent failed ({res.record.exit_reason.value})"
            _, tripped = ctx.record_step_error(step_key, stage, err_msg, category="agent_exec")
            if tripped or attempt_idx >= max_retries:
                ctx.escalate(step_key, "ESCALATED_OTHER", f"Step {step_key} failed: {err_msg}")
            current_assembled = AssembledPrompt(
                prompt_id=assembled.prompt_id,
                role_name=assembled.role_name,
                role_instructions=assembled.role_instructions,
                skills_block=assembled.skills_block,
                protocol_block=assembled.protocol_block,
                task_payload=(
                    f"上一次调用执行失败：\n{err_msg}\n\n请重新完成本次任务：\n{assembled.task_payload}"
                ),
            )
            continue

        raw_data = res.structured_output
        if raw_data is None and res.text_output:
            raw_data = extract_json_block(res.text_output)

        if raw_data is not None:
            try:
                parsed = payload_model.model_validate(raw_data)
                return parsed, res
            except ValidationError as exc:
                err_summary = "; ".join(
                    f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:8]
                )
        else:
            err_summary = "No valid JSON structured output returned."

        _, tripped = ctx.record_step_error(step_key, stage, err_summary, category="schema_validation")
        if tripped or attempt_idx >= max_retries:
            ctx.escalate(
                step_key,
                "ESCALATED_CHECK_FAILED",
                f"Schema validation failed after {attempt_idx + 1} attempt(s) in {step_key}: {err_summary}",
            )
        current_assembled = AssembledPrompt(
            prompt_id=assembled.prompt_id,
            role_name=assembled.role_name,
            role_instructions=assembled.role_instructions,
            skills_block=assembled.skills_block,
            protocol_block=assembled.protocol_block,
            task_payload=(
                f"你上一次的输出未通过严格 Schema 校验，具体错误如下：\n{err_summary}\n\n"
                f"请精准修复上述字段问题，并返回符合 Schema 的合法 JSON 对象。\n\n"
                f"原始任务数据：\n{assembled.task_payload}"
            ),
        )

    raise RuntimeError("Unreachable")
