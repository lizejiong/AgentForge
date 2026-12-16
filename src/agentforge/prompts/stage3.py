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
        f"你是一名独立的【只读】代码审查员（入口模式：`{entry_mode}`）。\n"
        "请用简洁自然的中文撰写问题标题、描述与修复建议，输出结构化 Finding（`FND-001` 等），准确标注严重度（`Blocker`/`Critical`/`Major`/`Minor`）、文件与行号以及根因分类（`root_cause`）。\n"
        "严重度判定原则：\n"
        "- 仅针对明确违反需求规格、接口契约或会引发真实缺陷的问题提出阻断级问题（`Blocker`/`Critical`/`Major`）；若某缺陷确实导致必选验收标准不满足，请标为 `Major` 以便自动修复，不要标为 `Minor`。\n"
        "- 若规格包含《E2E 测试资产维护清单》，需核查对应 `e2e/specs/*.spec.yaml` 是否已按清单新建或更新并覆盖全部必跑 `case_id`。\n"
        "- 不要针对超出需求契约范围的极端边缘字符或主观风格偏好吹毛求疵；若未发现实质问题，请返回空的 `findings` 列表。"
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
        "严格审计原则：\n"
        "- 每条判为 `Verified` 的验收标准，必须在 `evidence_case_ids` 中绑定下方真实通过用例列表中的用例 ID。\n"
        "- 抽查测试真实性与需求匹配度：请用 Read 工具抽查关键测试代码，若测试把被测核心逻辑本身架空替换，或测试内容与需求不符（例如测了下单却没测退款），即使测试全绿也严禁判为 `Verified`。\n"
        "- `Minor` 级别代码审查建议属于非阻断参考项，不得仅因存在 `Minor` 级别的未关闭建议而将测试已真实覆盖并通过的验收标准判为 `Failed`。\n"
        "- 当 `test-report.yaml` 处于 `raw_output` 模式缺少可定位的 `cases[]` 证据时，必须将对应验收标准判为 `Unverifiable`。\n"
        "- 输出的 `rationale` 面向业务/产品验收人阅读，请用简洁自然的中文说明核验结论与依据，不要在正文中生硬堆砌 `Verified`、`Failed`、`open`、`Code Review`、`Finding`、`S3-Audit` 等内部英文状态或步骤代号。"
    )
    payload = (
        f"必选 AC：{', '.join(required_acs)}\n"
        f"可选 AC：{', '.join(optional_acs)}\n\n"
        f"规格参考：\n{spec_summary[:5000]}\n\n"
        f"Code Review 记录：\n{findings_yaml}\n\n"
        f"实跑测试证据：\n{test_report_yaml}"
    )
    return assemble_prompt("stage3.audit", protocol=protocol, payload=payload, role=role)
