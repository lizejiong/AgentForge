"""Requirement analysis prompts (analyst role: R-Impact, R-Plan, R-Repair*)."""

from __future__ import annotations

from agentforge.config.roles import ResolvedRole
from agentforge.prompts.assembler import AssembledPrompt, assemble_prompt


def build_impact_selection_prompt(
    image_hint: str,
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    protocol = (
        "你当前以【只读模式】执行多仓需求影响范围筛选。\n"
        "请阅读 `sources/` 下的需求资料（含附图）和 `repositories.json` 中的仓库画像，"
        "选出需要进一步查阅代码的候选仓库，只返回候选列表里存在的 `repo_id`。"
    )
    payload = image_hint.strip() or "请直接查阅 `sources/` 与 `repositories.json`。"
    return assemble_prompt("analyst.impact", protocol=protocol, payload=payload, role=role)


def build_requirement_plan_prompt(
    title: str,
    *,
    single_repo_id: str | None,
    image_hint: str,
    dependency_rules: str,
    revision_block: str = "",
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    if single_repo_id is not None:
        protocol = (
            "你当前以【只读模式】编制统一的企业标准中文 PRD。\n"
            "请完整阅读 `sources/` 下的所有原始资料并对照 `repos/` 中的代码实现，"
            "把非结构化的文字、文档或截图统一整理成清晰、可实施、可测试的标准化 PRD 结构。\n"
            "输出协议硬约束：\n"
            "- `goal` 写明核心业务目标，`non_goals` 写明明确不做的边界（可为空列表）。\n"
            f"- `repositories` 仅包含本仓库 `{single_repo_id}`（`role=write`），明确写出改动范围说明（`scope`）。\n"
            "- `requirements` 为每条需求提供唯一 `REQ-*` 编号、简洁标题（`title`）、完整业务规则与异常边界（`description`）以及归属仓库（`repo_ids`）。\n"
            "- `acceptance` 为每条验收提供唯一 `AC-*` 编号并关联 `req_ids` 和 `repo_ids`；当前为单仓库需求，所有验收项必须为仓内验收（scope=repository），至少包含 1 条必选（required=true）验收，禁止生成 scope=integration 验收项，command 留空。\n"
            "- `clarifications` 列出真正影响实现且未明确的歧义问题，尽量为每题给出推荐方案（`recommended`），`decision` 留空待人工确认；若已有确认结论请保留。\n"
            "- `dependencies` 必须为空列表 `[]`。\n"
            "仅返回符合给定 JSON Schema 的结构化 PRD 数据。"
        )
    else:
        protocol = (
            "你当前以【只读模式】编制统一的企业标准多仓中文 PRD。\n"
            "请完整阅读 `sources/` 下的所有原始资料并对照 `repos/` 中的代码实现，"
            "把非结构化的文字、文档或截图统一整理成清晰、可实施、可测试的标准化 PRD 结构。\n"
            "输出协议硬约束：\n"
            "- `goal` 写明核心业务目标，`non_goals` 写明明确不做的边界（可为空列表）。\n"
            "- `repositories` 列入明确选择的仓库和角色，对候选仓库给出修改或只读参考的明确范围说明（`scope`）。\n"
            "- `requirements` 为每条需求提供唯一 `REQ-*` 编号、简洁标题（`title`）、完整业务规则与异常边界（`description`）以及归属仓库（`repo_ids`）。\n"
            "- `acceptance` 为每条验收提供唯一 `AC-*` 编号并关联 `req_ids` 和 `repo_ids`；每个改动仓至少有 1 条必选（`required=true`）仓内验收（`scope=repository`），跨仓端到端场景写入 `integration` 验收，联调命令 `command` 留空。\n"
            "- `clarifications` 列出真正影响实现且未明确的歧义问题，尽量为每题给出推荐方案（`recommended`），`decision` 留空待人工确认；若已有确认结论请保留。\n"
            f"- {dependency_rules}\n"
            "仅返回符合给定 JSON Schema 的结构化 PRD 数据。"
        )
    payload_parts = [f"需求标题：{title}"]
    if image_hint.strip():
        payload_parts.append(image_hint.strip())
    if revision_block.strip():
        payload_parts.append(revision_block.strip())
    return assemble_prompt(
        "analyst.plan",
        protocol=protocol,
        payload="\n\n".join(payload_parts),
        role=role,
    )


def build_repair_dependencies_prompt(
    dependency_rules: str,
    error: str,
    context_json: str,
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    protocol = f"只修正交付计划的 `dependencies`，输出修正后的合法 JSON 列表。{dependency_rules}"
    payload = f"校验错误：{error}\n\n仓库、契约和待修正依赖：\n{context_json}"
    return assemble_prompt("analyst.repair_dependencies", protocol=protocol, payload=payload, role=role)


def build_repair_plan_prompt(
    error: str,
    current_plan_json: str,
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    protocol = (
        "刚才生成的统一 PRD 结构校验未通过。"
        "请仅针对该校验错误修正当前结构化 PRD（保持原有业务内容与澄清项不变），并返回合法的 DeliveryPlan JSON。"
    )
    payload = f"校验错误：{error}\n\n当前结构化 PRD：\n{current_plan_json}"
    return assemble_prompt("analyst.repair_plan", protocol=protocol, payload=payload, role=role)


def build_requirement_td_prompt(
    title: str,
    *,
    writable_repos: list[str],
    image_hint: str = "",
    revision_block: str = "",
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    repo_scope = (
        f"本次改动仓库为 `{writable_repos[0]}`。"
        if len(writable_repos) == 1
        else f"本次涉及多个改动仓库（{', '.join(writable_repos)}），请按仓库分节说明改动方案，并确保跨仓接口与数据契约完全对齐。"
    )
    protocol = (
        "你当前以【只读模式】为 AgentForge Stage 1 编制技术设计文档（`td.md`）。\n"
        "请完整阅读工作区内的 `prd.md`、`sources/` 原始资料以及 `repos/` 下各仓库的真实源码，"
        "直接输出清晰、结构化的中文 Markdown 技术设计正文（不要包裹在多余的代码块或寒暄中），至少包含以下章节：\n"
        "1. 总体方案与改动范围（基于 `repos/` 真实文件与模块职责）\n"
        "2. 接口、数据结构与状态流转设计\n"
        "3. 核心实现路径与关键边界/异常处理\n"
        "4. 验收标准（`AC-*`）实现映射与测试策略\n"
        "约束：\n"
        f"- {repo_scope}\n"
        "- 仅提出与 `prd.md` 直接相关的最小必要改动，遵循仓库现有架构与代码风格。\n"
        "- 不要修改任何文件，只输出技术设计 Markdown 正文。"
    )
    payload_parts = [f"需求标题：{title}"]
    if image_hint.strip():
        payload_parts.append(image_hint.strip())
    if revision_block.strip():
        payload_parts.append(revision_block.strip())
    return assemble_prompt(
        "stage1.td",
        protocol=protocol,
        payload="\n\n".join(payload_parts),
        role=role,
    )
