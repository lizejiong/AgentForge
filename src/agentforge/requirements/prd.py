"""Deterministic renderer for the unified enterprise multi-repo PRD and repository slices."""

from __future__ import annotations

from agentforge.requirements.models import DeliveryPlan, RequirementRecord
from agentforge.requirements.plan import repository_acceptance


def _escape_cell(text: str) -> str:
    return " ".join(text.replace("|", "\\|").splitlines()).strip()


def render_enterprise_prd(record: RequirementRecord, plan: DeliveryPlan) -> str:
    """Render the single canonical enterprise multi-repo PRD Markdown."""
    candidate_by_id = {c.repo_id: c for c in record.candidates}
    upstream_map: dict[str, list[str]] = {r.repo_id: [] for r in plan.repositories}
    for dep in plan.dependencies:
        upstream_map.setdefault(dep.consumer, []).append(dep.producer)

    status_label = "已冻结" if record.approved_at else "草稿（待审批）"
    repo_summary = "、".join(
        f"`{r.repo_id}`（{'改动' if r.role == 'write' else '只读参考'}）"
        for r in plan.repositories
    )

    lines: list[str] = [
        f"# {record.title}",
        "",
        "| 属性 | 内容 |",
        "| --- | --- |",
        f"| **需求编号** | `{record.requirement_id}`（v{record.version}） |",
        f"| **所属项目** | `{record.project_id}` |",
        f"| **状态** | {status_label} |",
        f"| **涉及仓库** | {repo_summary} |",
        "",
        "## 1. 背景与目标",
        "",
        f"- **核心目标**：{plan.goal}",
    ]
    non_goals = [g.strip() for g in plan.non_goals if g.strip()]
    if non_goals:
        lines.append("- **非目标（Out of Scope）**：")
        for item in non_goals:
            lines.append(f"  - {item}")
    else:
        lines.append("- **非目标（Out of Scope）**：无额外排除范围说明。")

    single_repo = len(plan.repositories) == 1
    if single_repo:
        lines.extend(
            [
                "",
                "## 2. 仓库范围",
                "",
                "| 仓库 | 角色 | 基准分支 | 负责范围 |",
                "| --- | --- | --- | --- |",
            ]
        )
        for repo in plan.repositories:
            cand = candidate_by_id.get(repo.repo_id)
            base_ref = f"`{cand.base_ref}`" if cand else "—"
            role_text = "改动" if repo.role == "write" else "只读参考"
            lines.append(
                f"| `{repo.repo_id}` | {role_text} | {base_ref} | {_escape_cell(repo.scope)} |"
            )
    else:
        lines.extend(
            [
                "",
                "## 2. 仓库范围与执行顺序",
                "",
                "| 仓库 | 角色 | 基准分支 | 负责范围 | 前置依赖 |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for repo in plan.repositories:
            cand = candidate_by_id.get(repo.repo_id)
            base_ref = f"`{cand.base_ref}`" if cand else "—"
            role_text = "改动" if repo.role == "write" else "只读参考"
            upstreams = upstream_map.get(repo.repo_id, [])
            dep_text = "、".join(f"`{u}`" for u in upstreams) if upstreams else ("—" if repo.role == "reference" else "无（可并行）")
            lines.append(
                f"| `{repo.repo_id}` | {role_text} | {base_ref} | {_escape_cell(repo.scope)} | {dep_text} |"
            )

    lines.extend(["", "## 3. 需求清单", ""])
    for item in plan.requirements:
        repos_tag = "、".join(f"`{rid}`" for rid in item.repo_ids)
        lines.append(f"### {item.id} · {item.title}")
        if not single_repo:
            lines.append(f"- **涉及仓库**：{repos_tag}")
        lines.append(f"- **详细规则**：{item.description}")
        lines.append("")

    lines.append("## 4. 接口与数据契约" if single_repo else "## 4. 接口与跨仓契约")
    lines.append("")
    if plan.contracts:
        for contract in plan.contracts:
            repos_tag = "、".join(f"`{rid}`" for rid in contract.repo_ids)
            lines.append(f"### `{contract.id}`（{repos_tag}）")
            lines.append("")
            lines.append(contract.content.strip())
            lines.append("")
    else:
        lines.append("无额外接口契约说明。" if single_repo else "无跨仓共享契约变更。")
        lines.append("")

    has_integration = any(ac.scope == "integration" for ac in plan.acceptance)
    if single_repo and not has_integration:
        lines.extend(
            [
                "## 5. 验收标准",
                "",
                "| 编号 | 级别 | 关联需求 | 验收条件 |",
                "| --- | --- | --- | --- |",
            ]
        )
        for ac in plan.acceptance:
            level = "必选" if ac.required else "可选"
            reqs_text = ", ".join(f"`{rid}`" for rid in ac.req_ids)
            lines.append(
                f"| `{ac.id}` | {level} | {reqs_text} | {_escape_cell(ac.description)} |"
            )
    else:
        lines.extend(
            [
                "## 5. 验收标准",
                "",
                "| 编号 | 级别 | 范围 | 涉及仓库 | 关联需求 | 验收条件 |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for ac in plan.acceptance:
            level = "必选" if ac.required else "可选"
            scope_text = "跨仓联调" if ac.scope == "integration" else "仓内"
            repos_text = ", ".join(f"`{rid}`" for rid in ac.repo_ids)
            reqs_text = ", ".join(f"`{rid}`" for rid in ac.req_ids)
            lines.append(
                f"| `{ac.id}` | {level} | {scope_text} | {repos_text} | {reqs_text} | {_escape_cell(ac.description)} |"
            )

    lines.extend(["", "## 6. 澄清与决策记录", ""])
    if plan.clarifications:
        for idx, item in enumerate(plan.clarifications, start=1):
            qid = item.id.strip() or f"Q-{idx}"
            lines.append(f"- **{qid}**：{item.question}")
            if item.recommended.strip():
                lines.append(f"  - 推荐方案：{item.recommended.strip()}")
            decision = item.decision.strip() or "（待人工确认）"
            lines.append(f"  - **最终结论**：{decision}")
    else:
        lines.append("无待澄清事项。")

    images = [s for s in record.sources if s.kind == "image"]
    if images:
        lines.extend(["", "## 7. 参考截图", ""])
        for img in images:
            lines.append(f"- `{img.source_id}` · {img.name}")

    if plan.e2e_test_plan is not None and plan.e2e_test_plan.enabled:
        e2e = plan.e2e_test_plan
        lines.extend(["", "## 8. E2E 验收计划", ""])
        lines.append(f"- **目标执行仓库**：`{e2e.target_repo_id}`")
        if e2e.regression_tags:
            lines.append("- **回归标签**：" + "、".join(f"`{t}`" for t in e2e.regression_tags))
        for case in e2e.cases:
            req_tag = "必跑" if case.required else "可选"
            ac_tag = ", ".join(case.ac_ids)
            lines.append(
                f"- **{case.case_id}** [{req_tag} · {case.kind} · {case.action}] (`{case.target_path}`, {ac_tag})：{case.summary}"
            )

    return "\n".join(lines).rstrip() + "\n"


def render_repo_prd(record: RequirementRecord, plan: DeliveryPlan, repo_id: str) -> str:
    """Render the repository-scoped PRD Markdown matching the unified enterprise format."""
    scope = next(repo.scope for repo in plan.repositories if repo.repo_id == repo_id)
    local_acs = repository_acceptance(plan, repo_id)
    shared_acs = [
        ac for ac in plan.acceptance if ac.scope == "integration" and repo_id in ac.repo_ids
    ]
    req_ids = {req_id for ac in [*local_acs, *shared_acs] for req_id in ac.req_ids}
    items = [item for item in plan.requirements if item.id in req_ids or repo_id in item.repo_ids]

    lines: list[str] = [
        f"# {record.title}（{repo_id}）",
        "",
        "## 1. 背景与本仓范围",
        "",
        f"- **总体目标**：{plan.goal}",
        f"- **本仓职责（`{repo_id}`）**：{scope}",
    ]
    non_goals = [g.strip() for g in plan.non_goals if g.strip()]
    if non_goals:
        lines.append("- **非目标**：" + "；".join(non_goals))

    lines.extend(["", "## 2. 本仓需求清单", ""])
    for item in items:
        lines.append(f"- **{item.id}** · {item.title}：{item.description}")

    lines.extend(["", "## 3. 本仓验收标准", ""])
    for ac in local_acs:
        opt_tag = "" if ac.required else " [可选]"
        req_tag = ", ".join(ac.req_ids)
        desc = " ".join(ac.description.splitlines()).strip()
        lines.append(f"- **{ac.id}**{opt_tag} ({req_tag}): {desc}")

    if (
        plan.e2e_test_plan is not None
        and plan.e2e_test_plan.enabled
        and plan.e2e_test_plan.target_repo_id == repo_id
    ):
        e2e = plan.e2e_test_plan
        lines.extend(["", "## 4. E2E 测试资产维护清单", ""])
        lines.append(
            "- AgentForge 负责自动维护本仓 E2E 测试资产（`e2e/specs/*.spec.yaml` 与 `e2e/nodes/index.mjs`），严禁硬编码测试 URL 或密钥。"
        )
        for case in e2e.cases:
            req_tag = "必跑" if case.required else "可选"
            ac_tag = ", ".join(case.ac_ids)
            lines.append(
                f"- **{case.case_id}** [{req_tag} · {case.kind} · {case.action}] (`{case.target_path}`, {ac_tag})：{case.summary}"
            )

    return "\n".join(lines).rstrip() + "\n"


def render_repo_context(
    record: RequirementRecord,
    plan: DeliveryPlan,
    repo_id: str,
    image_paths: list[str],
) -> str:
    """Render supplementary cross-repo context, contracts, decisions, and original inputs."""
    shared_acs = [
        ac for ac in plan.acceptance if ac.scope == "integration" and repo_id in ac.repo_ids
    ]
    contracts = [contract for contract in plan.contracts if repo_id in contract.repo_ids]
    text_sources = [s for s in record.sources if s.kind == "text" and s.content.strip()]

    sections: list[str] = ["# 已确认的交付上下文"]
    if shared_acs:
        sections.append(
            "## 跨仓联调验收\n\n"
            + "\n".join(f"- **{ac.id}** ({', '.join(ac.repo_ids)}): {ac.description}" for ac in shared_acs)
        )
    for contract in contracts:
        sections.append(f"## 共享契约 `{contract.id}`\n\n{contract.content.strip()}")
    if plan.clarifications:
        sections.append(
            "## 已确认澄清结论\n\n"
            + "\n".join(
                f"- **{item.id or f'Q-{idx}'}** {item.question}\n  - 结论：{item.decision}"
                for idx, item in enumerate(plan.clarifications, start=1)
            )
        )
    if image_paths:
        sections.append(
            "## 参考截图（请直接读取以下图片文件核对视觉/交互细节）\n\n"
            + "\n".join(f"- `{p}`" for p in image_paths)
        )
    for source in text_sources:
        sections.append(f"## 原始资料：{source.name}\n\n{source.content.strip()}")
    return "\n\n".join(sections).rstrip() + "\n"
