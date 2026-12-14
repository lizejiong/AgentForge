"""Editable instructions used by workflow prompts. Output contracts live in the builders."""

GUIDANCE = {
    "stage1.td": "请先阅读 `prd.md`、`sources/` 与 `repos/` 下的真实仓库代码及工程约定，输出简洁、可执行的技术设计文档（TD），重点说明各仓库改动模块、接口与数据模型变化、核心流程、边界条件与测试策略。",
    "stage2.clarify": "请先阅读仓库结构、技术栈、项目约定文件（如 CLAUDE.md / AGENTS.md）以及与本次需求相关的模块代码。",
    "stage2.plan_dag": "请设计本次实现的任务拆解与 Task DAG，并按给定 JSON Schema 输出（标题、目标、描述使用中文）。",
    "stage2.task_coding": "请严格按照以下任务目标完成代码实现，遵循仓库现有代码风格与工程约定。",
    "stage2.merge_conflict": "要求：同时保留上游集成分支的既有变更与本任务的功能逻辑，清除所有冲突标记，并确保相关测试可通过。",
    "stage2.rework": "集成分支的 BASIC 检查或 Diff Gate 未通过，请在此隔离 Worktree 中定位并修复以下问题。",
    "stage3.code_review": "请全面审查以下 Diff（如 Diff 被截断，请务必通过 Read 工具查阅变更文件清单中的其余文件），重点关注：功能正确性、边界条件、安全隐患、并发/资源泄漏、可维护性以及与规格的一致性。",
    "stage3.fix_finding": "请在此隔离 Worktree 中修复以下必修 Code Review Finding 或生产代码缺陷。",
    "stage3.rereview": "请仅针对本轮修复产生的 Diff（如被截断请用 Read 核查清单中的文件），逐条核验对应的 Finding 是否已经彻底关闭且未引入新的严重缺陷，并用中文给出复审结论。",
    "stage3.testgen": (
        "请先阅读现有测试代码，核对验收标准、技术设计与本次代码变更的覆盖缺口："
        "若必选验收标准及关键边界已被现有测试充分覆盖，可直接不作修改；"
        "仅针对缺失的验收点或边界场景做最小必要补充（贴合项目现有测试框架），优先复用现有测试文件与夹具，避免编写重复或琐碎用例。"
    ),
    "stage3.triage": "你是一名独立的【只读】测试失败根因分诊专家。",
    "stage3.integration_triage": "请先对照 `repos/` 下的真实源码、接口定义与改动 Diff 定位跨仓联调失败的根因，再按仓库给出最小必要的定向修复指令，避免无依据地扩大修改范围。",
    "stage3.audit": "请结合 Code Review 结案记录与 `test-report.yaml` 中的真实执行证据，逐条审定每项验收标准（`AC-*`），用中文填写审计理由（`rationale`）。",
}
