"""Structured read-only invocation with bounded schema repair."""

from __future__ import annotations

from dataclasses import replace
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from agentforge.adapters.base import AgentAdapter, ExitReason, InvocationResult
from agentforge.config.roles import ResolvedRole
from agentforge.config.schema import RoleName
from agentforge.prompts.assembler import AssembledPrompt, extract_json_block
from agentforge.stages.context import StageContext, invoke_readonly_isolated

T = TypeVar("T", bound=BaseModel)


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
            current_assembled = replace(
                assembled,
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
        current_assembled = replace(
            assembled,
            task_payload=(
                f"你上一次的输出未通过严格 Schema 校验，具体错误如下：\n{err_summary}\n\n"
                f"请精准修复上述字段问题，并返回符合 Schema 的合法 JSON 对象。\n\n"
                f"原始任务数据：\n{assembled.task_payload}"
            ),
        )

    raise RuntimeError("Unreachable")
