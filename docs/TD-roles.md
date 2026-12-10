# AgentForge 可配置角色（Configurable Roles）技术设计文档

| 属性 | 内容 |
| --- | --- |
| **文档编号** | `TD-AF-002` |
| **基线架构** | [TD-AF-001 (`v1.1.2`)](./TD.md) |
| **状态** | 已确认（v4 — 零历史包袱 + 四层继承 + 提示词三层拆分 + 评估调优预留钩子） |
| **覆盖范围** | **全量一次落地**：四层配置继承 + 7 角色矩阵 + 独立 CLI/Model/推理档位 + 提示词三层拆分与 `prompts/` 拆包 + 协议层 Skills + 受控 MCP 白名单挂载 + 评估调优留痕钩子 + 记账/预检/Web UI |

---

## 1. 设计原则与核心红线

当前处于开发阶段，**不做任何历史配置或旧表结构的向后兼容**，用最干净的一等抽象一次性替换原有 `default_agent` / `review_agent` 二元路由：

- **彻底移除旧接口**：删除 `AgentConfig.default_agent`、`AgentConfig.review_agent`、`effective_review_agent()` 与 `StageContext.get_agent()`；全链路统一通过 `RoleResolver` 调度。
- **直接更新 SQLite DDL**：直接修改 `src/agentforge/kernel/store.py` 建表语句，不写 `ALTER TABLE` 历史迁移代码。
- **严格校验（Fail-Fast）**：所有新增/重构配置模型统一启用 `ConfigDict(extra="forbid")`，废弃字段或拼写错误立即报错。

同时严守 `TD-AF-001` 的四条工程红线：

1. **只读步骤零副作用（TD §5.2）**：`mode == "read_only"` 步骤严禁挂载 `access != "read_only"` 的 MCP；Skill 与自定义 Prompt 注入绝不向 Worktree 写临时文件，确保 Layer 1 / Layer 2 事后只读核对 100% 通过。
2. **MCP 默认全禁（Deny-by-Default）**：未在 Role 中显式声明 `mcps` 时，三家 CLI 在读写模式下统一屏蔽宿主机全局 MCP。
3. **控制面无宿主机绝对路径（TD §2.1）**：所有控制面 DTO 仅暴露逻辑标识（`role_name`、`cli`、`model`、`skill_names`、`mcp_names`、`source`），不泄露宿主机路径。
4. **续聊指纹一致性**：同一步骤若 `(cli, model, reasoning_effort, mcps)` 发生变化，自动降级为新会话（`downgraded_new_session = True`），严禁跨 CLI / 跨配置强行续聊。

---

## 2. 四层配置继承（默认全局统一，按需逐层局部覆盖）

1. **第 1 层：系统内置默认**（开箱即用，零配置可运行）
2. **第 2 层：全局统一配置**（`~/.agentforge/org-config.yaml` 或 `$AGENTFORGE_HUB/org-config.yaml`，含全局配置 + 技术栈 `profiles`）
3. **第 3 层：业务项目级覆盖**（`BusinessProject.agent`，存放在 `~/.agentforge/hub/projects/`）
4. **第 4 层：单仓库级覆盖**（`<repo>/.agentforge/config.yaml`，仅写本仓差异项）

- 单仓 CLI（`af run`）：`第 1 层 → 第 2 层 → 第 4 层`
- 多仓需求分析（`R-Analyze`）：`第 1 层 → 第 2 层 → 第 3 层`
- 多仓下发的单仓 Run：`第 1 层 → 第 2 层 → 第 3 层 → 第 4 层`

---

## 3. 内置 7 个标准角色（`RoleName`）与解析规则

| `RoleName` | 默认执行模式 | 对应步骤 |
| :--- | :--- | :--- |
| `analyst` | `read_only` | `R-Impact`、`R-Plan`、`R-RepairDependencies`、`R-RepairPlan` |
| `planner` | `read_only` | `S2-Clarify`、`S2-Plan` |
| `coder` | `workspace_write` | `S2-Task:*`、`S2-Rework:*` |
| `fixer` | `workspace_write` | `S2-Conflict:*`、`S3-CRFix:*`、`S3-TriageFix:*` |
| `testgen` | `workspace_write` | `S3-TestGen:*` |
| `reviewer` | `read_only` | `S3-CR`、`S3-ReReview:*`、`S3-Triage:*` |
| `auditor` | `read_only` | `S3-Audit` |

角色内解析规则（`roles.<role> → defaults`）：
- `cli`：`roles.<role>.cli` ?? `defaults.cli`
- `model` / `reasoning_effort`：优先取角色自身；若未设且 `resolved_cli == defaults.cli`，继承 `defaults.*`；跨 CLI 不继承模型名，防止跨厂商串味。
- `prompt` / `prompt_file` / `rules`：角色自身配置（按 `prompt_file` → `prompt` → `rules` 顺序拼装）。
- `skills`：`dedup(defaults.skills + roles.<role>.skills)`，可通过 `inherit_skills: false` 关闭继承。
- `mcps`：仅取 `roles.<role>.mcps`（不进 `defaults`），只读角色硬性禁止 `access == "write"`。
- `timeout_sec` / `max_budget_usd`：`roles.<role>.*` ?? `guardrails.*`。

---

## 4. 提示词三层拆分与协议层 Skills

- 拆分为 `src/agentforge/prompts/{assembler,analyst,stage2,stage3}.py` 与 `src/agentforge/stages/context.py`。
- 每条提示词由 `PromptAssembler` 统一拼装三层：
  1. **角色指令 / 规则 / 挂载 Skills 层**（完全可配置，供未来自动调优写回）；
  2. **内核协议约束层**（内置锁定，保护门禁契约）；
  3. **动态任务载荷层**（运行时需求、规格、Diff、失败日志、测试证据等）。
- 协议层 Skills 查找顺序：`config.agent.skills.paths > <repo>/.agentforge/skills > <org_dir>/skills > ~/.agentforge/skills`，附带 `references/` 目录通过 `--add-dir` 只读挂载，零 Worktree 污染。

---

## 5. 适配器与执行器（Model / 推理档位 / 受控 MCP）

- **Claude Code**：`--model`、`--effort`（按探测）、无 MCP 时 `--disallowedTools mcp__*`；有白名单 MCP 时写临时 `mcp_config.json` + `--mcp-config <path> --strict-mcp-config` + `--allowedTools` 追加白名单工具。
- **OpenAI Codex**：`-m`、`-c model_reasoning_effort=...`、无 MCP 时读写统一 `-c mcp_servers={}`；有白名单 MCP 时通过 `-c mcp_servers={...}` 精确覆盖白名单。
- **Antigravity CLI (`agy`)**：`--model`、无 MCP 时读写统一 deny `mcp(*)`；有白名单 MCP 时在临时 settings 注入白名单 `mcpServers` + 精确 allow 并在只读 hook 放行白名单 `read_only` MCP。
- **执行器硬门禁**：`InvocationRunner` 在调用前执行只读 MCP 兜底阻断、CLI 能力预检阻断（`model_selection` / `mcp_scoping`）与 `session_fingerprint` 续聊降级保护。

---

## 6. 数据库、预留评估钩子、CLI 与 Web 控制台

- `step_states` 新增 `session_fingerprint TEXT`。
- `invocations` 新增 `role_name`、`prompt_id`、`attempt`、`trigger_reason`、`model`、`reasoning_effort`、`skills_json`、`mcps_json`。
- 每次 Run（及多仓 `R-Analyze`）启动时落盘不可变 `role_snapshot.json`，为未来 0–100 自动打分、卡壳归因与规则/Prompt 调优写回提供完整实验基线。
- `af doctor` 输出 7 角色逐项体检；`af cost` 输出按角色/模型归因汇总；Web 控制台支持全局与业务项目级角色配置管理及步骤角色/模型展示。
