"""Stage 2 prompts (planner / coder / fixer)."""

from __future__ import annotations

from agentforge.config.roles import ResolvedRole
from agentforge.prompts.assembler import AssembledPrompt, assemble_prompt


def build_req_context_prompt(
    requirement: str,
    lite: bool = False,
    image_paths: list[str] | None = None,
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    mode_hint = "轻量快速澄清（最多提出 3 个最关键的问题）" if lite else "完整的仓库上下文分析与需求澄清"
    protocol = (
        f"你当前以【只读模式】为 AgentForge 执行：{mode_hint}。\n"
        "请先阅读仓库结构、技术栈、项目约定文件（如 CLAUDE.md / AGENTS.md）以及与本次需求相关的模块代码。\n"
        "请用中文输出一份清晰的 Markdown 格式仓库上下文说明（`repo-context.md`），然后换行输出精确分隔符：\n"
        "===QUESTIONS_JSON===\n"
        "并在分隔符后输出一个 JSON 对象，格式如下：\n"
        '{"questions": [{"id": "Q-1", "question": "问题描述", "blocker": false, "recommended_option": "A", "options": [{"key": "A", "label": "选项标题", "description": "选项说明"}]}]}\n'
        "要求：\n"
        "- 如需求已足够清晰无需追问，可返回 `{\"questions\": []}`。\n"
        "- 每个问题尽量给出 `recommended_option`；仅当存在无法自行假设的阻断性歧义时才标记 `blocker: true` 且不填推荐项。"
    )
    img_block = (
        "\n\n附带参考截图（请直接用 Read 工具或多模态输入查看）：\n"
        + "\n".join(f"- {p}" for p in image_paths)
        if image_paths
        else ""
    )
    payload = f"用户需求描述：\n{requirement}{img_block}"
    return assemble_prompt("stage2.clarify", protocol=protocol, payload=payload, role=role)


def build_plan_dag_prompt(
    spec_summary: str,
    required_acs: list[str],
    require_tasks_acs: bool,
    existing_task_ids: list[str] | None = None,
    feedback: str = "",
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    ac_instr = (
        "当前为 `--lite` 或手写方案模式（无 PRD），你必须在 `acceptance_criteria` 中定义清晰可测的验收标准（`AC-001`、`AC-002` 等，至少包含 1 条 `required: true`），并在 `tasks[].ac_refs` 中关联承接。"
        if require_tasks_acs
        else f"每一条必选验收标准（{', '.join(required_acs)}）都必须至少被一个任务的 `ac_refs` 承接。"
    )
    existing_note = (
        f"\n- 此前周期已完成的任务 ID（严禁复用，请按更大序号递增命名新补充任务 `TASK-*`）：{', '.join(existing_task_ids)}"
        if existing_task_ids
        else ""
    )
    protocol = (
        "请设计本次实现的任务拆解与 Task DAG，并按给定 JSON Schema 输出（标题、目标、描述使用中文）。\n"
        "强约束规则：\n"
        "- 每个任务使用 `TASK-001`、`TASK-002` 等递增编号。\n"
        "- 预计修改文件（`expected_files`）存在交集的任务，必须通过 `depends_on` 声明串行依赖，严禁同波次并行修改同一文件。\n"
        "- 任务依赖图必须为有向无环图（DAG），不能存在循环依赖。\n"
        "- 为每个任务声明清晰的目标与行为验收点（`acceptance_criteria`）；任务自检由引擎统一使用仓库配置的测试入口执行，请将 `self_check_cmd` 留空。\n"
        f"- {ac_instr}"
        f"{existing_note}"
    )
    fb = f"\n\n需要修正的 Plan Gate 报错或人工评审意见：\n{feedback}" if feedback else ""
    payload = f"规格与上下文：\n{spec_summary[:10000]}{fb}"
    return assemble_prompt("stage2.plan_dag", protocol=protocol, payload=payload, role=role)


def build_task_coding_prompt(
    task_yaml: str,
    spec_summary: str,
    error_feedback: str = "",
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    protocol = (
        "你当前处于【读写模式】，运行在本次任务专属的隔离 Git Worktree 中。\n"
        "请严格按照以下任务目标完成代码实现，遵循仓库现有代码风格与工程约定。\n"
        "红线约束：\n"
        "- 仅改动与本任务相关的文件，禁止修改 `.agentforge/runs/*/spec/*` 及无关模块。\n"
        "- 严禁遗留 `TODO:`、`FIXME:`、`NotImplementedError`、`todo!()` 等占位符或空实现。\n"
        "- 严禁在代码中硬编码任何密钥或 Token。"
    )
    fb = (
        f"\n\n上一次任务自检未通过，真实日志如下：\n{error_feedback[:4000]}\n请定位根因并彻底修复。"
        if error_feedback
        else ""
    )
    payload = f"当前分配任务：\n{task_yaml}\n\n规格参考：\n{spec_summary[:6000]}{fb}"
    return assemble_prompt("stage2.task_coding", protocol=protocol, payload=payload, role=role)


def build_merge_conflict_prompt(
    task_id: str,
    conflicted_files: list[str],
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    protocol = (
        "你当前处于【读写模式】，正在隔离的任务 Worktree 中解决 Git 合并冲突。\n"
        "要求：同时保留上游集成分支的既有变更与本任务的功能逻辑，清除所有冲突标记，并确保相关测试可通过。"
    )
    payload = f"任务 ID：{task_id}\n冲突文件：{', '.join(conflicted_files)}"
    return assemble_prompt("stage2.merge_conflict", protocol=protocol, payload=payload, role=role)


def build_rework_prompt(
    failure_report: str,
    spec_summary: str,
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    protocol = (
        "集成分支的 BASIC 检查或 Diff Gate 未通过，请在此隔离 Worktree 中定位并修复以下问题。\n"
        "红线约束：严禁修改 `.agentforge/runs/*/spec/*`，严禁硬编码密钥或遗留占位符。"
    )
    payload = f"失败详情：\n{failure_report[:6000]}\n\n规格参考：\n{spec_summary[:4000]}"
    return assemble_prompt("stage2.rework", protocol=protocol, payload=payload, role=role)
