"""Prompt builders and shared read-only / self-heal stage execution helpers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TypeVar

import yaml
from pydantic import BaseModel, ValidationError

from agentforge.adapters.base import (
    AgentAdapter,
    ExitReason,
    InvocationResult,
    ReadOnlyCapabilityError,
    TaskDelegation,
)
from agentforge.adapters.runner import InvocationRunner, get_adapter
from agentforge.config.schema import AgentForgeConfig
from agentforge.contracts.base import to_strict_json_schema
from agentforge.contracts.spec import QuestionsPayload
from agentforge.kernel.artifacts import ArtifactManager
from agentforge.kernel.command_runner import CommandRunner
from agentforge.kernel.error_signature import compute_error_signature, update_error_repeat
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.lock import RunLock
from agentforge.kernel.store import EventLog, RunRecord, StateStore, StepStateRecord, utc_now_iso

T = TypeVar("T", bound=BaseModel)


class StagePauseSignal(Exception):
    """Control-flow signal indicating the run has paused (PAUSED_HITL, ESCALATED, CANCELING, etc.)."""

    def __init__(self, status: str, reason: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message


class CrossStageRollbackSignal(Exception):
    """Control-flow signal requesting a cross-stage rollback (e.g. Stage 3 -> Stage 1 or Stage 2)."""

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
    skip_plan_approval: bool = False
    requirement_text: str = ""
    manual_spec_text: str = ""
    reference_paths: dict[str, str] = field(default_factory=dict)
    image_paths: list[str] = field(default_factory=list)
    ro_seq: int = 0
    # Optional test hook for crash injection right after git commit and before SQLite UPDATE
    post_merge_commit_hook: Callable[[str, str], None] | None = None
    extra_state: dict[str, Any] = field(default_factory=dict)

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

    def get_agent(self, role: str = "default") -> AgentAdapter:
        name = (
            self.config.agent.effective_review_agent()
            if role == "review"
            else self.config.agent.default_agent
        )
        return self.adapter_factory(name)

    def pause_hitl(self, step_key: str, draft_paths: list[str], message: str, extra: dict[str, Any] | None = None) -> None:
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

    def record_step_error(self, step_key: str, stage: str, error_text: str, category: str) -> tuple[StepStateRecord, bool]:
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
    adapter: AgentAdapter,
    step_key: str,
    stage: str,
    objective: str,
    prompt: str,
    output_model: type[BaseModel] | None = None,
    session_id_to_resume: str | None = None,
    allow_main_repo_change: bool = False,
) -> InvocationResult:
    """Execute a read-only agent step in a disposable detached worktree with 2-layer verification (TD §5.2)."""
    ctx.check_cancel()
    integ_head = ctx.git.get_head_sha(ctx.integration_dir)
    ro_wt = ctx.git.create_readonly_worktree(ctx.run.run_slug, step_key, ctx.next_ro_seq(), integ_head)
    before_snap = ctx.git.capture_main_repo_snapshot(ctx.run.orig_branch)

    output_dir = ctx.repo_root / ".agentforge" / "state" / "runs" / ctx.run.run_slug / "tmp_out" / step_key.replace(":", "_")
    output_dir.mkdir(parents=True, exist_ok=True)

    schema = to_strict_json_schema(output_model) if output_model is not None else None
    delegation = TaskDelegation(
        run_id=ctx.run.run_id,
        cycle=ctx.run.current_cycle,
        step_key=step_key,
        mode="read_only",
        objective=objective,
        prompt=prompt,
        workspace_path=ro_wt,
        workspace_commit_sha=integ_head,
        output_dir=output_dir,
        read_only_dirs=[Path(p) for p in ctx.reference_paths.values()],
        image_paths=[Path(p) for p in ctx.image_paths if Path(p).is_file()],
        session_id_to_resume=session_id_to_resume,
        output_schema=schema,
        timeout_sec=ctx.config.guardrails.step_timeout_sec,
        max_budget_usd=ctx.config.guardrails.max_budget_usd,
    )

    def _on_sid(sid: str) -> None:
        ctx.upsert_step(step_key, stage, status="RUNNING", session_id=sid)

    try:
        res = await ctx.runner.invoke(adapter, delegation, on_session_id=_on_sid)
    except ReadOnlyCapabilityError as exc:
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

    # Layer 1: hard block on any read-only worktree dirty state or integration HEAD change
    if not check.layer1_ok:
        ctx.escalate(
            step_key,
            "ESCALATED_OTHER",
            f"READONLY_VIOLATION_DETECTED: temp worktree clean={check.temp_worktree_clean} "
            f"(dirty={check.temp_dirty_files}), temp_head_ok={check.temp_head_unchanged}, "
            f"integration_head_ok={check.integration_head_unchanged}",
            extra={"code": "READONLY_VIOLATION_DETECTED", "dirty_files": check.temp_dirty_files},
        )

    # Layer 2: explainable pause on main working tree / orig_branch change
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
    adapter: AgentAdapter,
    step_key: str,
    stage: str,
    objective: str,
    prompt: str,
    payload_model: type[T],
    session_id: str | None = None,
    allow_main_repo_change: bool = False,
) -> tuple[T, InvocationResult]:
    """Run a read-only structured output step with schema validation and self-heal (max 2 retries)."""
    max_retries = ctx.config.guardrails.max_schema_self_heal
    current_prompt = prompt
    current_sid = session_id

    for attempt in range(max_retries + 1):
        res = await invoke_readonly_isolated(
            ctx=ctx,
            adapter=adapter,
            step_key=step_key,
            stage=stage,
            objective=objective,
            prompt=current_prompt,
            output_model=payload_model,
            session_id_to_resume=current_sid,
            allow_main_repo_change=allow_main_repo_change,
        )
        current_sid = res.record.session_id or current_sid
        if res.record.exit_reason != ExitReason.SUCCEEDED:
            err_msg = res.record.error_summary or f"Agent failed ({res.record.exit_reason.value})"
            _, tripped = ctx.record_step_error(step_key, stage, err_msg, category="agent_exec")
            if tripped or attempt >= max_retries:
                ctx.escalate(step_key, "ESCALATED_OTHER", f"Step {step_key} failed: {err_msg}")
            current_prompt = f"Previous invocation failed with error:\n{err_msg}\n\nPlease retry:\n{prompt}"
            continue

        raw_data = res.structured_output
        if raw_data is None and res.text_output:
            raw_data = _extract_json_block(res.text_output)

        if raw_data is not None:
            try:
                parsed = payload_model.model_validate(raw_data)
                return parsed, res
            except ValidationError as exc:
                err_summary = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:8])
        else:
            err_summary = "No valid JSON structured output returned."

        _, tripped = ctx.record_step_error(step_key, stage, err_summary, category="schema_validation")
        if tripped or attempt >= max_retries:
            ctx.escalate(
                step_key,
                "ESCALATED_CHECK_FAILED",
                f"Schema validation failed after {attempt + 1} attempt(s) in {step_key}: {err_summary}",
            )
        current_prompt = (
            f"你上一次的输出未通过严格 Schema 校验，具体错误如下：\n{err_summary}\n\n"
            f"请精准修复上述字段问题，并返回符合 Schema 的合法 JSON 对象。\n\n原始任务说明：\n{prompt}"
        )

    raise RuntimeError("Unreachable")


def _extract_json_block(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    for match in re.finditer(r"```(?:json|yaml)?\s*\n([\s\S]*?)```", text):
        block = match.group(1).strip()
        try:
            obj = json.loads(block)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            try:
                obj = yaml.safe_load(block)
                if isinstance(obj, dict):
                    return obj
            except yaml.YAMLError:
                continue
    return None


def extract_context_and_questions(text: str) -> tuple[str, QuestionsPayload]:
    """Split FR-S1-01 combined output into (repo-context.md, QuestionsPayload)."""
    marker = "===QUESTIONS_JSON==="
    if marker in text:
        ctx_md, q_part = text.split(marker, 1)
        data = _extract_json_block(q_part) or {"questions": []}
        try:
            return ctx_md.strip(), QuestionsPayload.model_validate(data)
        except ValidationError:
            return ctx_md.strip(), QuestionsPayload(questions=[])

    # Fallback: try extracting trailing fenced JSON/YAML block containing "questions"
    data = _extract_json_block(text)
    if data and "questions" in data:
        try:
            q_payload = QuestionsPayload.model_validate(data)
            return text.strip(), q_payload
        except ValidationError:
            pass
    return text.strip(), QuestionsPayload(questions=[])


# ---------------------------------------------------------------------------
# 提示词模板（中文团队友好，保留协议 ID 与 Schema 英文键名）
# ---------------------------------------------------------------------------
def build_req_context_prompt(
    requirement: str, lite: bool = False, image_paths: list[str] | None = None
) -> str:
    mode_hint = "轻量快速澄清（最多提出 3 个最关键的问题）" if lite else "完整的仓库上下文分析与需求澄清"
    img_block = (
        "\n附带参考截图（请直接用 Read 工具或多模态输入查看）：\n"
        + "\n".join(f"- {p}" for p in image_paths)
        + "\n"
        if image_paths
        else ""
    )
    return (
        f"你当前以【只读模式】为 AgentForge 执行：{mode_hint}。\n"
        f"用户需求描述：\n{requirement}\n"
        f"{img_block}\n"
        "请先阅读仓库结构、技术栈、项目约定文件（如 CLAUDE.md / AGENTS.md）以及与本次需求相关的模块代码。\n"
        "请用中文输出一份清晰的 Markdown 格式仓库上下文说明（`repo-context.md`），然后换行输出精确分隔符：\n"
        "===QUESTIONS_JSON===\n"
        "并在分隔符后输出一个 JSON 对象，格式如下：\n"
        '{"questions": [{"id": "Q-1", "question": "问题描述", "blocker": false, "recommended_option": "A", "options": [{"key": "A", "label": "选项标题", "description": "选项说明"}]}]}\n'
        "要求：\n"
        "- 如需求已足够清晰无需追问，可返回 `{\"questions\": []}`。\n"
        "- 每个问题尽量给出 `recommended_option`；仅当存在无法自行假设的阻断性歧义时才标记 `blocker: true` 且不填推荐项。"
    )


def build_draft_prd_prompt(requirement: str, repo_context: str, decisions_yaml: str, feedback: str = "") -> str:
    fb = f"\n需要重点落实的评审/修改意见：\n{feedback}\n" if feedback else ""
    return (
        "请用中文起草一份简洁、可测试的产品需求文档（`prd.md`），直接输出纯 Markdown 正文（不要包裹在 JSON 中）。\n"
        "必须满足以下契约锚点：\n"
        "- 包含规范的 Markdown 标题层级（`#` / `##`）。\n"
        "- 使用带编号的需求标识（`REQ-001`、`REQ-002` 等）。\n"
        "- 使用带编号的验收标准（`AC-001`、`AC-002` 等）；可选项请标注 `[可选]` 或 `[optional]`。\n"
        "- 清晰列出目标与非目标、核心场景、边界条件与异常处理。\n\n"
        f"原始需求：\n{requirement}\n\n"
        f"仓库上下文：\n{repo_context[:6000]}\n\n"
        f"澄清决策记录：\n{decisions_yaml[:4000]}\n{fb}"
    )


def build_gen_td_prompt(prd_md: str, repo_context: str, feedback: str = "") -> str:
    fb = f"\n需要修正的验证问题或评审意见：\n{feedback}\n" if feedback else ""
    return (
        "你当前处于【只读模式】，请深入阅读仓库相关代码后，用中文输出纯 Markdown 格式的技术设计文档（`td.md`）。\n"
        "文档必须包含：\n"
        "- 整体方案与架构选型说明\n"
        "- 受影响的模块与精确文件路径（引用既有文件时请核实路径真实存在）\n"
        "- 接口与数据契约、异常处理与边界策略\n"
        "- 逐条映射到 PRD 中所有必选 `AC-*` 的实现落点\n"
        "- 测试策略（单测 / Mock / 轻量集成）与主要风险\n\n"
        f"已冻结的 PRD：\n{prd_md[:10000]}\n\n"
        f"仓库上下文：\n{repo_context[:4000]}\n{fb}"
    )


def build_verify_td_prompt(prd_md: str, td_md: str, required_acs: list[str]) -> str:
    return (
        "你是一名独立的【只读】技术设计评审员，请对照真实代码库和 `prd.md` 严格核查 `td.md`。\n"
        "核查重点：\n"
        "1. 是否存在 API 或文件路径幻觉（核实 TD 引用的既有文件/接口在仓库中真实存在）\n"
        "2. 是否与仓库现有架构和编码约定冲突\n"
        f"3. 是否完整覆盖所有必选验收标准：{', '.join(required_acs)}\n"
        "请用中文填写描述和建议，并严格按给定 JSON Schema 返回结果。\n\n"
        f"PRD：\n{prd_md[:6000]}\n\nTD：\n{td_md[:10000]}\n"
    )


def build_plan_dag_prompt(
    spec_summary: str,
    required_acs: list[str],
    require_tasks_acs: bool,
    existing_task_ids: list[str] | None = None,
    feedback: str = "",
) -> str:
    ac_instr = (
        "当前为 `--lite` 或手写方案模式（无 PRD），你必须在 `acceptance_criteria` 中定义清晰可测的验收标准（`AC-001`、`AC-002` 等，至少包含 1 条 `required: true`），并在 `tasks[].ac_refs` 中关联承接。"
        if require_tasks_acs
        else f"每一条必选验收标准（{', '.join(required_acs)}）都必须至少被一个任务的 `ac_refs` 承接。"
    )
    existing_note = (
        f"此前周期已完成的任务 ID（严禁复用，请按更大序号递增命名新补充任务 `TASK-*`）：{', '.join(existing_task_ids)}\n"
        if existing_task_ids
        else ""
    )
    fb = f"\n需要修正的 Plan Gate 报错或人工评审意见：\n{feedback}\n" if feedback else ""
    return (
        "请设计本次实现的任务拆解与 Task DAG，并按给定 JSON Schema 输出（标题、目标、描述使用中文）。\n"
        "强约束规则：\n"
        "- 每个任务使用 `TASK-001`、`TASK-002` 等递增编号。\n"
        "- 预计修改文件（`expected_files`）存在交集的任务，必须通过 `depends_on` 声明串行依赖，严禁同波次并行修改同一文件。\n"
        "- 任务依赖图必须为有向无环图（DAG），不能存在循环依赖。\n"
        "- 为每个任务声明清晰的目标与行为验收点（`acceptance_criteria`）；任务自检由引擎统一使用仓库配置的测试入口执行，请将 `self_check_cmd` 留空。\n"
        f"- {ac_instr}\n"
        f"{existing_note}"
        f"\n规格与上下文：\n{spec_summary[:10000]}\n{fb}"
    )


def build_task_coding_prompt(task_yaml: str, spec_summary: str, error_feedback: str = "") -> str:
    fb = f"\n上一次任务自检未通过，真实日志如下：\n{error_feedback[:4000]}\n请定位根因并彻底修复。\n" if error_feedback else ""
    return (
        "你当前处于【读写模式】，运行在本次任务专属的隔离 Git Worktree 中。\n"
        "请严格按照以下任务目标完成代码实现，遵循仓库现有代码风格与工程约定。\n"
        "红线约束：\n"
        "- 仅改动与本任务相关的文件，禁止修改 `.agentforge/runs/*/spec/*` 及无关模块。\n"
        "- 严禁遗留 `TODO:`、`FIXME:`、`NotImplementedError`、`todo!()` 等占位符或空实现。\n"
        "- 严禁在代码中硬编码任何密钥或 Token。\n\n"
        f"当前分配任务：\n{task_yaml}\n\n"
        f"规格参考：\n{spec_summary[:6000]}\n{fb}"
    )


def build_merge_conflict_prompt(task_id: str, conflicted_files: list[str]) -> str:
    return (
        f"当前任务 Worktree（{task_id}）在合并最新集成分支时发生 Git 冲突，请在此目录内解决冲突。\n"
        f"冲突文件：{', '.join(conflicted_files)}\n"
        "要求：同时保留上游集成分支的既有变更与本任务的功能逻辑，清除所有冲突标记，并确保相关测试可通过。"
    )


def build_rework_prompt(failure_report: str, spec_summary: str) -> str:
    return (
        "集成分支的 BASIC 检查或 Diff Gate 未通过，请在此隔离 Worktree 中定位并修复以下问题。\n"
        f"失败详情：\n{failure_report[:6000]}\n\n"
        f"规格参考：\n{spec_summary[:4000]}\n"
    )


def _summarize_diff_files(diff_text: str) -> list[tuple[str, int, int, int, int]]:
    """Extract (file_path, start_offset, end_offset, added_lines, removed_lines) from unified diff."""
    starts = [m.start() for m in re.finditer(r"(?m)^diff --git ", diff_text)]
    if not starts:
        return []
    entries: list[tuple[str, int, int, int, int]] = []
    for idx, start in enumerate(starts):
        end = starts[idx + 1] if idx + 1 < len(starts) else len(diff_text)
        chunk = diff_text[start:end]
        old_file: str | None = None
        new_file: str | None = None
        added = 0
        removed = 0
        for line in chunk.splitlines():
            if line.startswith("--- "):
                raw = line[4:].strip()
                if raw != "/dev/null":
                    old_file = raw[2:] if raw.startswith("a/") else raw
            elif line.startswith("+++ "):
                raw = line[4:].strip()
                if raw != "/dev/null":
                    new_file = raw[2:] if raw.startswith("b/") else raw
            elif line.startswith("+") and not line.startswith("+++"):
                added += 1
            elif line.startswith("-") and not line.startswith("---"):
                removed += 1
        path = new_file or old_file
        if not path:
            header = chunk.splitlines()[0]
            parts = header.split()
            if len(parts) >= 4:
                raw_b = parts[3]
                path = raw_b[2:] if raw_b.startswith("b/") else raw_b
            else:
                path = "(unknown)"
        entries.append((path, start, end, added, removed))
    return entries


def _format_diff_for_prompt(diff_text: str, max_chars: int) -> str:
    """Include full diff when within budget; otherwise explicitly report truncation and list all changed files."""
    if len(diff_text) <= max_chars:
        return diff_text

    cutoff = diff_text.rfind("\n", 0, max_chars)
    if cutoff <= 0:
        cutoff = max_chars
    excerpt = diff_text[:cutoff]
    remaining = len(diff_text) - len(excerpt)

    files = _summarize_diff_files(diff_text)
    manifest_lines: list[str] = []
    if files:
        manifest_lines.append(f"本次完整变更文件清单（共 {len(files)} 个文件，未完整展示的文件请务必使用 Read 工具阅读完整代码）：")
        for path, start, end, added, removed in files:
            if end <= cutoff:
                status = ""
            elif start < cutoff:
                status = " [部分截断，请用 Read 查看完整代码]"
            else:
                status = " [未在下方 Diff 中展示，请用 Read 查看完整代码]"
            manifest_lines.append(f"- `{path}` (+{added}/-{removed}){status}")

    notice_parts = [
        f"[注意：Diff 总长度 {len(diff_text)} 字符，超出内联上限（{max_chars} 字符），下方仅展示前 {len(excerpt)} 字符，已省略 {remaining} 字符。]",
        *manifest_lines,
        "",
        excerpt,
        f"\n... [Diff 已截断，剩余 {remaining} 字符已省略；请使用 Read 工具核查上方清单中的未完整展示文件]",
    ]
    return "\n".join(notice_parts)


def build_code_review_prompt(diff_text: str, spec_summary: str, entry_mode: str) -> str:
    formatted_diff = _format_diff_for_prompt(diff_text, max_chars=14000)
    return (
        f"你是一名独立的【只读】Code Reviewer（入口模式：`{entry_mode}`）。\n"
        "请全面审查以下 Diff（如 Diff 被截断，请务必通过 Read 工具查阅变更文件清单中的其余文件），重点关注：功能正确性、边界条件、安全隐患、并发/资源泄漏、可维护性以及与规格的一致性。\n"
        "请用中文撰写问题标题、描述与修复建议，输出结构化 Finding（`FND-001` 等），准确标注严重度（`Blocker`/`Critical`/`Major`/`Minor`）、文件与行号以及根因分类（`root_cause`）。\n"
        "若未发现实质问题，请返回空的 `findings` 列表。\n\n"
        f"规格上下文：\n{spec_summary[:4000]}\n\n"
        f"待审查 Diff：\n{formatted_diff}\n"
    )


def build_fix_finding_prompt(findings_yaml: str, extra_context: str = "") -> str:
    return (
        "请在此隔离 Worktree 中修复以下必修 Code Review Finding 或生产代码缺陷。\n"
        "保持改动克制、聚焦问题本身，不要引入无关重构，也不要改动 `.agentforge/runs/*/spec/*`。\n\n"
        f"待修复项：\n{findings_yaml[:6000]}\n"
        f"{extra_context[:3000]}\n"
    )


def build_rereview_prompt(findings_yaml: str, fix_diff: str) -> str:
    formatted_diff = _format_diff_for_prompt(fix_diff, max_chars=10000)
    return (
        "你是一名独立的【只读】复审员（Re-Reviewer）。\n"
        "请仅针对本轮修复产生的 Diff（如被截断请用 Read 核查清单中的文件），逐条核验对应的 Finding 是否已经彻底关闭且未引入新的严重缺陷，并用中文给出复审结论。\n\n"
        f"本轮目标 Finding：\n{findings_yaml[:4000]}\n\n"
        f"本轮修复 Diff：\n{formatted_diff}\n"
    )


def build_testgen_prompt(diff_text: str, spec_summary: str, test_patterns: list[str], failure_context: str = "") -> str:
    fc = f"\n上一轮测试失败（分诊判定为测试代码缺陷 `TEST_DEFECT`），失败信息如下：\n{failure_context[:4000]}\n请针对性修正测试代码。\n" if failure_context else ""
    formatted_diff = _format_diff_for_prompt(diff_text, max_chars=10000)
    return (
        "请根据验收标准、技术设计和代码变更，补齐单元测试、Mock 场景及轻量集成测试（贴合项目现有测试框架）。\n"
        f"严格安检规则：仅允许新建或修改匹配以下测试文件规则的路径：{', '.join(test_patterns)}。\n"
        "严禁修改任何生产代码文件或 `.agentforge/runs/*/spec/*`！\n"
        "严禁删除已有测试用例，也严禁新增 `skip`/`only`/`xfail` 等跳过标记！\n\n"
        f"规格与验收标准：\n{spec_summary[:5000]}\n\n"
        f"实现 Diff：\n{formatted_diff}\n{fc}"
    )


def build_triage_prompt(test_excerpt: str, diff_text: str) -> str:
    formatted_diff = _format_diff_for_prompt(diff_text, max_chars=8000)
    return (
        "你是一名独立的【只读】测试失败根因分诊专家。\n"
        "请阅读以下测试失败日志和代码 Diff（如 Diff 被截断请用 Read 查看清单中的变更文件），用中文总结根因并将 `root_cause` 精确归类为以下之一：\n"
        "- `TEST_DEFECT`（测试代码本身写法、断言或 Mock 有误）\n"
        "- `IMPLEMENTATION_DEFECT`（生产代码逻辑缺陷）\n"
        "- `DESIGN_OR_PLAN_DEFECT`（设计或接口契约层面存在缺陷）\n"
        "- `REQUIREMENT_AMBIGUITY`（需求本身存在歧义需人工裁决）\n"
        "- `ENVIRONMENT_FAILURE`（运行环境、依赖或工具链故障）\n\n"
        f"测试失败日志：\n{test_excerpt[:6000]}\n\n"
        f"近期代码 Diff：\n{formatted_diff}\n"
    )


def build_audit_prompt(
    required_acs: list[str],
    optional_acs: list[str],
    spec_summary: str,
    findings_yaml: str,
    test_report_yaml: str,
) -> str:
    return (
        "你是一名独立的【只读】准出审计员。\n"
        "请结合 Code Review 结案记录与 `test-report.yaml` 中的真实执行证据，逐条审定每项验收标准（`AC-*`），用中文填写审计理由（`rationale`）。\n"
        "严格审计原则：\n"
        "- 每条判为 `Verified` 的 AC，必须在 `evidence_case_ids` 中绑定下方真实通过用例列表中的用例 ID。\n"
        "- 抽查测试真实性与需求匹配度：请用 Read 工具抽查关键测试代码，若测试把被测核心逻辑本身 Mock 掉了，或测试内容与需求不符（例如测了下单却没测退款），即使测试全绿也严禁判为 `Verified`。\n"
        "- 当 `test-report.yaml` 处于 `raw_output` 模式缺少可定位的 `cases[]` 证据时，必须将对应 AC 判为 `Unverifiable`。\n\n"
        f"必选 AC：{', '.join(required_acs)}\n"
        f"可选 AC：{', '.join(optional_acs)}\n\n"
        f"规格参考：\n{spec_summary[:5000]}\n\n"
        f"Code Review 记录：\n{findings_yaml}\n\n"
        f"实跑测试证据：\n{test_report_yaml}\n"
    )
