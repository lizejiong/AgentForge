"""Stage 3 prompts (reviewer / fixer / testgen / auditor)."""

from __future__ import annotations

from agentforge.config.roles import ResolvedRole
from agentforge.prompts.assembler import AssembledPrompt, assemble_prompt, format_diff_for_prompt


def build_code_review_prompt(
    diff_text: str,
    spec_summary: str,
    entry_mode: str,
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    formatted_diff = format_diff_for_prompt(diff_text, max_chars=14000)
    protocol = (
        f"你是一名独立的【只读】Code Reviewer（入口模式：`{entry_mode}`）。\n"
        "请全面审查以下 Diff（如 Diff 被截断，请务必通过 Read 工具查阅变更文件清单中的其余文件），重点关注：功能正确性、边界条件、安全隐患、并发/资源泄漏、可维护性以及与规格的一致性。\n"
        "请用中文撰写问题标题、描述与修复建议，输出结构化 Finding（`FND-001` 等），准确标注严重度（`Blocker`/`Critical`/`Major`/`Minor`）、文件与行号以及根因分类（`root_cause`）。\n"
        "若未发现实质问题，请返回空的 `findings` 列表。"
    )
    payload = f"规格上下文：\n{spec_summary[:4000]}\n\n待审查 Diff：\n{formatted_diff}"
    return assemble_prompt("stage3.code_review", protocol=protocol, payload=payload, role=role)


def build_fix_finding_prompt(
    findings_yaml: str,
    extra_context: str = "",
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    protocol = (
        "请在此隔离 Worktree 中修复以下必修 Code Review Finding 或生产代码缺陷。\n"
        "保持改动克制、聚焦问题本身，不要引入无关重构，也不要改动 `.agentforge/runs/*/spec/*`。"
    )
    extra = f"\n\n{extra_context[:3000]}" if extra_context else ""
    payload = f"待修复项：\n{findings_yaml[:6000]}{extra}"
    return assemble_prompt("stage3.fix_finding", protocol=protocol, payload=payload, role=role)


def build_rereview_prompt(
    findings_yaml: str,
    fix_diff: str,
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    formatted_diff = format_diff_for_prompt(fix_diff, max_chars=10000)
    protocol = (
        "你是一名独立的【只读】复审员（Re-Reviewer）。\n"
        "请仅针对本轮修复产生的 Diff（如被截断请用 Read 核查清单中的文件），逐条核验对应的 Finding 是否已经彻底关闭且未引入新的严重缺陷，并用中文给出复审结论。"
    )
    payload = f"本轮目标 Finding：\n{findings_yaml[:4000]}\n\n本轮修复 Diff：\n{formatted_diff}"
    return assemble_prompt("stage3.rereview", protocol=protocol, payload=payload, role=role)


def build_testgen_prompt(
    diff_text: str,
    spec_summary: str,
    test_patterns: list[str],
    failure_context: str = "",
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    formatted_diff = format_diff_for_prompt(diff_text, max_chars=10000)
    protocol = (
        "请根据验收标准、技术设计和代码变更，补齐单元测试、Mock 场景及轻量集成测试（贴合项目现有测试框架）。\n"
        f"严格安检规则：仅允许新建或修改匹配以下测试文件规则的路径：{', '.join(test_patterns)}。\n"
        "严禁修改任何生产代码文件或 `.agentforge/runs/*/spec/*`！\n"
        "严禁删除已有测试用例，也严禁新增 `skip`/`only`/`xfail` 等跳过标记！"
    )
    fc = (
        f"\n\n上一轮测试失败（分诊判定为测试代码缺陷 `TEST_DEFECT`），失败信息如下：\n{failure_context[:4000]}\n请针对性修正测试代码。"
        if failure_context
        else ""
    )
    payload = f"规格与验收标准：\n{spec_summary[:5000]}\n\n实现 Diff：\n{formatted_diff}{fc}"
    return assemble_prompt("stage3.testgen", protocol=protocol, payload=payload, role=role)


def build_triage_prompt(
    test_excerpt: str,
    diff_text: str,
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    formatted_diff = format_diff_for_prompt(diff_text, max_chars=8000)
    protocol = (
        "你是一名独立的【只读】测试失败根因分诊专家。\n"
        "请阅读以下测试失败日志和代码 Diff（如 Diff 被截断请用 Read 查看清单中的变更文件），用中文总结根因并将 `root_cause` 精确归类为以下之一：\n"
        "- `TEST_DEFECT`（测试代码本身写法、断言或 Mock 有误）\n"
        "- `IMPLEMENTATION_DEFECT`（生产代码逻辑缺陷）\n"
        "- `DESIGN_OR_PLAN_DEFECT`（设计或接口契约层面存在缺陷）\n"
        "- `REQUIREMENT_AMBIGUITY`（需求本身存在歧义需人工裁决）\n"
        "- `ENVIRONMENT_FAILURE`（运行环境、依赖或工具链故障）"
    )
    payload = f"测试失败日志：\n{test_excerpt[:6000]}\n\n近期代码 Diff：\n{formatted_diff}"
    return assemble_prompt("stage3.triage", protocol=protocol, payload=payload, role=role)


def build_audit_prompt(
    required_acs: list[str],
    optional_acs: list[str],
    spec_summary: str,
    findings_yaml: str,
    test_report_yaml: str,
    *,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    protocol = (
        "你是一名独立的【只读】准出审计员。\n"
        "请结合 Code Review 结案记录与 `test-report.yaml` 中的真实执行证据，逐条审定每项验收标准（`AC-*`），用中文填写审计理由（`rationale`）。\n"
        "严格审计原则：\n"
        "- 每条判为 `Verified` 的 AC，必须在 `evidence_case_ids` 中绑定下方真实通过用例列表中的用例 ID。\n"
        "- 抽查测试真实性与需求匹配度：请用 Read 工具抽查关键测试代码，若测试把被测核心逻辑本身 Mock 掉了，或测试内容与需求不符（例如测了下单却没测退款），即使测试全绿也严禁判为 `Verified`。\n"
        "- 当 `test-report.yaml` 处于 `raw_output` 模式缺少可定位的 `cases[]` 证据时，必须将对应 AC 判为 `Unverifiable`。"
    )
    payload = (
        f"必选 AC：{', '.join(required_acs)}\n"
        f"可选 AC：{', '.join(optional_acs)}\n\n"
        f"规格参考：\n{spec_summary[:5000]}\n\n"
        f"Code Review 记录：\n{findings_yaml}\n\n"
        f"实跑测试证据：\n{test_report_yaml}"
    )
    return assemble_prompt("stage3.audit", protocol=protocol, payload=payload, role=role)
