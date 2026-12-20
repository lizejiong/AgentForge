# AgentForge 外部资源治理与产物发布产品需求文档（PRD）

| 属性 | 内容 |
| --- | --- |
| **文档编号** | `PRD-AF-004` |
| **产品名称** | AgentForge |
| **模块主题** | 外部资源治理、受控变更门禁与产物回写发布（External Resource Governance & Artifact Publishing） |
| **版本** | `v1.3.0` |
| **状态** | 已评审冻结（Frozen，可直接进入 `TD-AF-004` 技术设计与研发） |
| **基线架构** | [PRD-AF-001 (`v1.2.4`)](./PRD.md) · [TD-AF-001 (`v1.1.2`)](./TD.md) · [TD-AF-002（可配置角色）](./TD-roles.md) · TD-AF-003（E2E 验收） |
| **产品定位** | 面向团队真实后端交付的端到端 AI 研发工作台（协议极简、强约定、与具体厂商零耦合） |
| **核心架构范式** | 内核确定性治理协议 + 受信 `stdio` MCP Filtering Proxy / 内核 MCP Client + 标准 MCP Provider |

> **v1.3.0 相对 v1.2.0 核心收口修订**：
> 1. **安全与凭证闭环**：确立“组织级权限上限（仓库只可缩权、不可扩权或篡改命令）+ Agent 进程环境变量白名单隔离 + 分职责最小权限身份”；首版固定 CLI→Proxy 为同环境 `stdio`；
> 2. **模式与状态机对齐**：补齐 `standard` / `lite` / `verify` 三模式外部副作用矩阵；拆分 Stage 2 **离线检查**与 **apply 后环境验证**以消除 BASIC 死锁；支持 Wave 分 Task 声明并确定性归并；补齐 `S3-Fix` / 人工救火 / `reverify` / 联调回派 / `revise` 修订的全路径外部契约复核；
> 3. **幂等对账与取证绑定**：写入 Provider 强制支持按幂等键反查状态与回执（`af_get_apply_status`）；共享 `test` 环境租约与环境版本绑定至验收/E2E 快照；`prod` 提单改用独立资格校验（排除草稿 PR 与过期证据）；
> 4. **信源防伪造与发布授权**：禁止 AI 自行填写 `Clarification.decision` 冒充 L1；Wiki/RAG 回写默认白名单摘要导出并校验数据密级与 ACL；`artifact_key` 绑定需求谱系 + 版本号防旧重试覆盖；
> 5. **全量协议一次成型与分层落位**：修正单仓库名 `agentforge.db` 与模块按依赖方向分层落位；内核协议一次完整落地全部 9 项 REQ，配合全品类离线 Mock Server 完成端到端自动化验收，公司内部 MCP Provider 可并行封装、即插即用。

---

## 1. 产品概述与愿景

### 1.1 背景与痛点

AgentForge 已建立基于 Git Worktree 隔离、契约门禁、实跑测试取证与 E2E 验收的端到端代码交付闭环。但在真实的企业后端研发流程中，一次需求交付远不止「修改并合并代码」，还高频涉及 **数据库（Schema/数据）、配置中心（Nacos/Apollo/Consul 等）、知识库（飞书/Confluence/Notion/RAG/Git-Docs）、权限服务（IAM/RBAC）、翻译平台（i18n）及现有 CI/DBA/发布工单系统**。

当前存在四大核心断层：

1. **需求分析与排障缺少外部真相，且外部文档可信度缺少分层**：`analyst`、`planner`、`reviewer` 只能读代码，无法直接核对真实表结构、测试配置、权限码规范与知识库历史设计；但若直接接入知识库而缺乏权威优先级与防伪造门禁，过期的 Wiki/RAG 又会反向误导 AI。
2. **测试环境联调与 E2E 高频卡点**：在 Stage 3 联调和 E2E 验收前，如果测试环境的配置开关、权限点、词条或 DDL 尚未同步，测试链路会直接失败，仍需人工逐个登录外部后台手工操作，且缺乏“最终受验提交对应哪一版环境状态”的绑定证据。
3. **多后台手工提单割裂且易漏项**：公司虽已有较成熟的 CI/CD、DBA 工单和配置发布平台，但流水线未与 AI 研发闭环打通，研发人员在交付后仍需在多个后台重复复制粘贴变更清单，极易出现「代码上线了，配置或权限漏配」的线上事故。
4. **知识资产无法自动沉淀与安全发布**：AgentForge 在需求冻结和验收交付阶段已产出高质量的 PRD、验收摘要与复盘结论，但缺少带权限边界与版本控制的标准化通道回写至团队 Wiki 或 RAG，导致知识库迅速过时。

### 1.2 产品定位与核心目标

AgentForge 不在内核中硬编码任何特定数据库、配置中心、知识库或工单系统，也不替代公司现有的 DBA/发布平台。内核仅定义技术栈无关的外部资源治理协议，所有外部系统统一通过**标准 MCP Provider** 接入，充当企业研发各外部系统的统一编排层与安全门禁。

| 核心目标 | 能力定义 |
| --- | --- |
| **新能力零历史包袱** | 对新增的外部资源配置字段与新增数据表直接采用干净的一等抽象与 `ConfigDict(extra="forbid")`，不做旧 `mcps.<name>.access` 兼容或回填；既有数据库（如 `run-reviews.db`）的既有升级机制保持不变。 |
| **单协议强约定 + 代理收口** | 所有外部系统一律通过标准 MCP 协议接入；组织级定义权限与入口上限，Agent 侧统一经同环境受信 `stdio` MCP Filtering Proxy 接入且采用进程环境变量白名单隔离，写入操作完全收归内核 MCP Client。 |
| **信源分层防误导** | 明确区分现状事实（As-Is）、目标意图（To-Be）与组织硬约束；知识库默认视为可能过期的弱参考，工程事实须经代码/实时环境核验，实质冲突强制人工拍板且禁止 AI 自行伪造 `decision`。 |
| **外部变更契约化与证据绑定** | 严禁 Coding Agent 在编码期间私自修改共享外部环境；Wave 编码按 Task 独立声明外部变更、合入后确定性归并；将**批准的变更、实际生效环境版本与最终受验提交**绑定为同一份验收证据。 |
| **双环境硬绑定** | 测试环境（`test`）走审批后直连生效（`direct_apply`，首选隔离实例/命名空间，共享环境持取证期租约）；生产/预发环境（`prod`）在满足独立提单资格后走对接现有平台 API 自动提单（`ticket_submit`）。 |
| **可对账幂等与受控补偿** | 写入 Provider 强制支持按幂等键反查状态与回执，执行前持久化意图、`plan_id` 与预期版本，支持崩溃对账与带版本前置条件的受控回滚。 |
| **受控产物沉淀** | 在显式授权的目的地上，通过白名单摘要与带版本条件的 Outbox 将规格与交付结论幂等回写至 Wiki 与 RAG，不泄露敏感内部细节且绝不阻塞主交付。 |

### 1.3 核心设计原则

1. **权限绑定「步骤 × 动作 × 身份」，组织层定上限**：同一外部系统只注册 1 个 MCP Provider，按 Operation 声明 `read` / `stateless` / `mutation`，但不同职责使用独立最小权限凭证；组织层锁定命令、地址与工具权限上限，项目层绑定目标，仓库/角色层只允许缩小范围。
2. **证据高于文档，人工高于推断**：外部知识库文档与运行态返回均视为不可信上下文；AI 不可自批 `Clarification.decision`，审批和验收结论必须绑定可核验的提交、清单摘要与环境版本。
3. **只覆盖主流闭环，协议一次完整成型**：固定两档环境（`test` / `prod`）、固定两种执行模式（`direct_apply` / `ticket_submit`）、固定两类产物回写里程碑（`on_spec_frozen` / `on_delivery_accepted`）；内核协议一次完整覆盖数据库、配置中心、知识库/RAG、权限、翻译及工单平台，不人为阉割品类，由 Provider 能力声明（`reversible`、静态安检规则、审批策略）控制不同系统的安全边界。
4. **强耦合卡点与弱耦合旁路分离**：前置外部变更阻塞环境验证并走 `PAUSED_HITL` 审批；事后文档回写走可补跑 Outbox，失败绝不影响主交付状态。
5. **非开发工程师友好**：信源冲突拍板、外部变更 Diff 审批、工单链接追踪与知识库发布预览/重试均在 `af ui` 提供清晰可视化交互。

### 1.4 范围边界与非目标

- **不做旧 `mcps.<name>.access` 兼容迁移**：新外部资源配置直接启用 Fail-Fast 校验（同时明确升级时对存量在途 Run 和历史只读审计记录的安全降级提示，不破坏既有非外部表升级）。
- **不兼容非 MCP 的自定义插件协议**：团队内部系统按统一标准封装为 MCP Server 接入，内核不支持额外的 HTTP Webhook、本地 Shell Hook 或离线导出分支。
- **不替代公司现有生产发布与审批系统**：`prod` 环境仅通过 `ticket_submit` 对接现有 DBA/配置/权限平台 API 自动提单，绝不直接改生产库或生产配置。
- **不做自定义工作流引擎与跨外部系统的分布式两阶段提交**：不支持自定义多级审批流或跨异构外部资源的强一致分布式事务，多外部资源变更通过单资源原子版本校验、可逆快照补偿与不可逆项明确人工指引治理。

---

## 2. 目标用户与核心场景

### 2.1 目标用户

| 角色 | 核心痛点 | 核心诉求 |
| --- | --- | --- |
| **一线后端开发** | 需求分析要翻多个后台，且老 Wiki 常与代码对不上；写完代码还要手工改测试环境、上线前手工提多张工单。 | AI 自动读取库表/配置/Wiki 上下文并以代码/实时环境核验；改动后在 `af ui` 一键审批生效测试环境，交付时自动提交生产工单。 |
| **测试工程师 / QA** | 测试环境经常因缺少配置开关或字段导致 E2E 阻塞，且多人共用环境易互相污染出假报告。 | E2E 运行前确认环境与变更已对齐，并将受验提交与环境版本绑定取证，发生漂移立即告警重验。 |
| **产品经理 / PM** | 需求评审冻结后的 PRD 与最终上线实现脱节，且担心内部技术细节误发到公共知识库。 | 按白名单摘要在规格冻结与交付后自动同步回授权 Wiki，原地更新同一文档并附带 PR 与工单链接。 |
| **平台 / 架构工程师** | 公司不同业务线技术栈各异，既要统一推广又要守住凭证与权限安全红线。 | 在组织级按标准 MCP 契约注册一次公司内部 Provider 并锁死权限上限，各业务项目填几行目标绑定即可安全复用。 |

### 2.2 核心场景

- **场景一：需求分析自动聚合外部上下文与信源纠偏（Stage 1）**：建需求时支持用户直接贴 Wiki 链接/文档 ID（精准 `af_kb_fetch`），同时 `analyst` 按需调用 `af_kb_search` 及库表/配置只读 MCP 核对现状；所有工程事实经源码与实时环境交叉核验，实质冲突生成 `source_conflict` 澄清项交由人工拍板。
- **场景二：编码阶段无状态辅助 + 按 Task 声明外部变更（Stage 2）**：`coder` 在隔离 Worktree 中编码，默认不挂载知识库以免受过期文档干扰，仅可按需调用授权的 `stateless` 工具；每个 Task 将涉及的配置/权限/词条/SQL 写入各自独立声明文件，全过程零外部写操作、进程环境零外部写凭证。
- **场景三：离线检查 → 测试环境审批生效 → 环境验证与 E2E（Stage 2 → Stage 3）**：Stage 2 合入并归并全部 Task 声明后，先跑离线检查（Build/Lint/离线单测/静态安检），随后触发 `ExternalChangeGate (test)` 生成 Diff 与风险报告；人工批准后在隔离实例或取证期租约保护下执行 `direct_apply`，冻结锚定清单并进入依赖环境的测试与 E2E 取证。
- **场景四：生产环境资格校验与自动提单（Delivery）**：满足独立生产提单资格（验收有效且各必需仓非草稿远端合入/满足发版条件）后，针对 `prod` 环境预演变更清单，人工批准后调用公司现有平台 MCP 自动创建工单并回传工单号与审批链接。
- **场景五：受控知识库与 RAG 沉淀（Milestone Outbox）**：按项目与目的地显式授权，仅导出白名单摘要字段并校验数据密级与 ACL；规格冻结发草稿、交付完成原地按需求谱系更新正式版（附 PR 与工单链接）并触发带 ACL 的 RAG 索引刷新。
- **场景六：联调/E2E 失败的环境漂移取证与受控补偿（Stage 3 & Review）**：出现环境不一致时输出结构化观测证据（预期目标/版本 vs 实际观测 vs 变更回执）避免误派代码修复；跨阶段回退、取消、人工救火或需求修订 `v2` 时按统一外部契约复核与补偿规则处理。

---

## 3. 总体架构与核心概念

### 3.1 Operation 级权限模型、组织上限与进程隔离

直接替换原有 `McpServerConfig.access: read_only | write`，在统一 MCP Provider 上按 **Operation（工具）级别** 划分三类权限，并通过四道防线保障安全边界：

| Operation 类型 | 语义与副作用 | 有效授权范围（按「入口 × 步骤 × 角色」） | 核心安全护栏 |
| --- | --- | --- | --- |
| `read` | 纯只读查询（查知识库、库表、配置、权限现状） | 仅按步骤授权经受信 `stdio` Proxy 调用；**知识库默认仅授权给 Stage 1（`analyst`/`planner`）与 Stage 3 排障（`reviewer`/`auditor`），Stage 2 编码步骤默认不挂载知识库** | 独立只读身份、Proxy 工具/参数/目标白名单校验、结果脱敏截断、新鲜度与不可信标签包裹 |
| `stateless` | 无状态计算（机器翻译、术语校验、静态检查） | 仅授权给 Stage 2 写步骤（`coder`/`fixer`/`testgen`）经受信 `stdio` Proxy 调用；只读步骤与 `READONLY_ROLES` 严禁挂载 | Proxy 工具白名单校验、单次超时熔断、单步调用次数限额、输入输出脱敏 |
| `mutation` | 外部状态写入或提单（改配置、加权限、跑 DDL、提工单、写 Wiki/RAG） | **严禁暴露给任何外部 Coding Agent CLI**；仅由内核 MCP Client 在 `ExternalChangeGate` 或 `ArtifactPublisher` 中确定性调用 | 独立写/提单/发布身份、静态安检、审批绑定、原子版本校验、幂等回执对账、受控回滚 |

**四道硬安全防线**：
1. **组织层定权限上限**：MCP Provider 的可执行入口、服务地址、凭证引用与允许工具集合仅在组织层（`org-config.yaml`）注册并作为不可突破的上限；项目层仅绑定资源目标；仓库配置（`.agentforge/config.yaml`）与角色配置**只允许缩减工具或资源范围，严禁新增、覆盖命令/地址或扩大权限**。
2. **Agent 进程环境变量白名单隔离**：拉起外部 Coding Agent CLI 时不再复制宿主机完整 `os.environ`，改用显式环境变量白名单；外部测试写入、生产提单、产物发布凭证**严禁进入 Agent 子进程环境**，也不得通过 CLI 命令行参数明文传递。
3. **受信 `stdio` MCP Filtering Proxy（面向 Agent）**：首版固定 CLI→Proxy 为同环境 `stdio` 传输（由 CLI 按单次调用隔离配置拉起同环境内受信 Proxy 入口，Windows 使用可直接执行入口，Docker 使用镜像内路径）。Proxy 在每次调用时同时校验工具名、参数与目标资源，未授权 MCP 方法默认拒绝，并在内核边界执行脱敏、截断、限额与上游认证注入；管道关闭时回收全部后代进程。
4. **内核 MCP Client（面向 Gate/Publisher）**：`ExternalChangeGate`、`ExternalReconciler` 与 `ArtifactPublisher` 由调用方直接通过内核内置标准 MCP Client（支持 `stdio` 与 `Streamable HTTP`）连接上游 Provider，独立管理连接与进程清理。

### 3.2 三种交付模式的外部副作用矩阵

为严格对齐 AgentForge 现有的三种交付模式（避免 `lite`/`verify` 建档自动写入 `approved_at` 引发误发布），明确各模式行为边界：

| 交付模式 | Stage 1 知识库与只读上下文 | `on_spec_frozen` Wiki 回写 | Stage 2 外部变更声明与 `test` 门禁 | Stage 3 外部只读核对 | `prod` 提单与 `on_delivery_accepted` |
| --- | --- | --- | --- | --- | --- |
| **`standard`** | 启用（支持人贴链接 + 按需检索 + L1-L4 冲突拍板） | **自动入队**（仅在人工批准冻结规格版本时触发，且需目的地已显式授权） | 启用（离线检查 → `ExternalChangeGate(test)` → 环境验证） | 启用 | 满足独立提单资格后启用；交付与提单完成后触发正式回写 |
| **`lite`** | 按需启用只读上下文（仓内轻量澄清） | **默认不自动触发**（无需求级人工 PRD 批准；允许用户事后显式点击发布） | 允许声明；启用 `test` 写入须经独立 `PAUSED_HITL` 审批 | 启用 | 若有受验外部变更且满足资格可走 `prod` 提单；回写需显式触发或按项目策略开启 |
| **`verify`** | 仅允许只读核对目标环境现状 | **禁止** | **禁止**（无 Stage 2 写入口；若缺少前置环境则产出阻断证据） | 启用（只读核对） | **禁止**（纯验证模式不触发生产提单与文档发布） |
| **任一模式且 `include_stage3=false`** | 同上 | 同上 | 仅允许声明与 `af_plan` 预演，**禁止执行 `af_apply`**（无后续受验承接） | 不适用 | **禁止** |

### 3.3 信源权威优先级与防伪造裁决协议

将 **现状事实（As-Is）**、**目标意图（To-Be）** 与 **组织硬约束** 分开裁决，彻底消除优先级自相矛盾与 AI 自批漏洞：

| 维度 | 权威优先级顺序 | 裁决与防伪造规则 |
| --- | --- | --- |
| **现状事实（As-Is：现在是什么）** | 人工当场提供的实证纠偏（L1） > 受验源码（`repos/`）与实时只读环境现态（L3） > 知识库文档（L4，仅参考） | 凡落入 PRD/TD 的字段、接口、表结构、配置键必须经 L3 核验；知识库与 L3 不一致时以 L3 为准并标为 `drift_detected`；源码与实时环境（L3 内部）不一致时禁止瞎猜，必须标为冲突项。 |
| **目标意图（To-Be：这次要改成什么）** | 人工拍板结论（L1） > 本次需求原始输入（`sources/`，L2） > 既有代码实现惯例（L3） | 允许本次需求明确覆盖旧代码行为；知识库（L4）不参与覆盖 L2，仅补充业务术语与历史背景。 |
| **组织硬约束（安全/合规/跨团队规范）** | 确定性策略与权限门禁 > 人工显式审批裁决（L1） | 若知识库记载了合规/风控/跨团队硬约束且与 L2/L3 冲突，**严禁 AI 静默丢弃或擅自改写**，必须生成 `category = "source_conflict"` 澄清项交由人工拍板。 |

**防 AI 伪造 L1 硬规则**：
- `DeliveryPlan` 中由模型产出的 `Clarification` **严禁自行填充 `decision`**（解析阶段内核强制清空或拒收非空模型 `decision`，模型仅可填写 `recommended`）；
- `decision` 只能由人工审批/确认接口写入，并同步持久化**确认主体、时间戳、所引证据与适用需求修订版本**；冻结门禁校验该人工记录并将其纳入冻结规格摘要。

### 3.4 统一 MCP Provider 契约

所有外部系统封装为标准 MCP Server，内核识别以下三组标准工具契约：

1. **上下文与辅助工具（Agent 经受信 `stdio` Proxy 调用）**
   - 知识库读契约：
     - `af_kb_search(query, scope?, top_k?, include_deprecated?) -> list[DocSnippet]`
     - `af_kb_fetch(doc_id) -> DocContent`（人工贴入的 Wiki 链接先解析为已绑定 Provider 内的 `doc_id`，复用同一 ACL 与范围校验）
   - 强制可信度元数据：返回必须包含 `doc_id`、`title`、`source_type`（`wiki` / `rag` / `standard_spec`）、`doc_status`（`published` / `draft` / `deprecated`，默认过滤非 `published`）、`doc_version`、`updated_at` 与可选 `external_url`。Proxy 自动附加 `trust_level = "reference_only"` 与按时间阈值计算的 `staleness_warning`。
   - 其他只读/无状态工具（查 DB Schema、查配置、查权限码、机翻、术语校验）按标准 MCP Tool 暴露并在组织层标注 `read` 或 `stateless`。
2. **外部状态变更契约（内核 `ExternalChangeGate` 与 `ExternalReconciler` 调用）**
   - `af_inspect(resource_ref)`：读取远端现态及规范化版本指纹 `current_version`；
   - `af_plan(resource_ref, change_spec)`：Dry-Run 预演，返回 `plan_id`、结构化 Diff、风险等级（`low` / `medium` / `high`）、静态安检结果、`reversible` 标识、`expected_version`、`plan_hash` 及（对可逆操作）写前可引用的 `snapshot_ref`（或由写前准备阶段生成）；
   - `af_apply(resource_ref, plan_id, mode, idempotency_key, expected_version)`：按 `direct_apply` 或 `ticket_submit` 执行，**Provider 必须在执行时原子校验 `expected_version`**，返回回执（含 `apply_status`、`snapshot_id`、`after_version` 或 `ticket_id` / `ticket_url`）；
   - `af_get_apply_status(resource_ref, idempotency_key)`：**写入 Provider 必备契约**，按幂等键精确查询该次操作的真实状态（`not_found` / `in_progress` / `applied` / `partially_applied` / `failed` / `unknown`）及原始回执，彻底解决崩溃窗口靠现态盲猜的问题；
   - `af_rollback(resource_ref, snapshot_id, idempotency_key, expected_current_version)`：对 `reversible = true` 变更按快照幂等回滚，**必填 `expected_current_version`**，远端版本偏离时拒绝盲回滚并返回漂移错误。
   - *(可选租约扩展)* 共享测试环境 Provider 支持 `af_acquire_lease` / `af_release_lease`（按规范化物理目标管理取证窗口租约）。
3. **产物发布契约（内核 `ArtifactPublisher` 调用）**
   - `af_publish(resource_ref, artifact_key, title, markdown_content, metadata, expected_pub_version?, existing_external_id?) -> { external_id, external_url, pub_version }`。
   - 支持按 `artifact_key` 与 `expected_pub_version` 做条件更新（防止旧修订的迟到重试覆盖新版）；RAG Provider 必须继承源文档 ACL 并记录需求谱系与修订版本。

### 3.5 双环境、双执行模式与存储边界

| 环境等级 | 覆盖范围 | 强制执行模式 | 审批策略 | 隔离与行为规范 |
| --- | --- | --- | --- | --- |
| `test` | 隔离测试实例/命名空间（首选）或共享联调环境 | `direct_apply` | 默认 `hitl`（可逆低风险项可配 `auto`） | 离线检查通过后预演 Diff；审批后在隔离实例或覆盖整段取证窗口的租约下直连生效，将实际环境版本与变更回执绑定进验收与 E2E 快照。 |
| `prod` | 预发、生产环境 | `ticket_submit` | 强制 `hitl` | 满足独立生产提单资格后预演变更清单，记录可核验审批主体与摘要，自动向公司现有平台 API 提单并回传工单链接。 |

**存储归属与既有库边界（对齐真实文件名）**：

| 存储库 | 物理路径 | 新增/相关职责 | 升级策略 |
| --- | --- | --- | --- |
| **单仓状态库（`StateStore`）** | `<repo>/.agentforge/state/agentforge.db` | 新增 `external_change_plans`、`external_applied_changes`：记录单仓 `test` 变更预演、审批绑定摘要、未决 `pending_apply_id`、执行回执与历史 `cycle` 回滚记录。 | 新表直接建表，不做旧外部字段回填。 |
| **全局 Hub 库（`RequirementStore`）** | `$AGENTFORGE_HUB/requirements.db`（默认 `~/.agentforge/hub/requirements.db`） | 新增 `external_prod_changes`、`external_publications`：记录需求级 `prod` 聚合预演、提单资格与工单回执、共享测试租约状态，以及带领取租约的产物发布 Outbox 队列。 | 新表直接建表，保留既有业务项目与需求表兼容。 |
| **评审配置库（`ReviewDatabase`）** | 全局配置旁 `run-reviews.db` | 保持既有 `user_version` 迁移机制；快照同步冻结非敏感资源绑定与策略版本，并将有效权限摘要纳入 `session_fingerprint`。 | 保留既有迁移，不因外部治理重构破坏历史复盘库。 |

### 3.6 端到端状态机与交互流

```mermaid
flowchart TB
    subgraph REQ["Requirement 级编排 (RequirementController - standard 模式主路径)"]
        R1["R-Analyze / R-TD: 需求分析与规划\n人贴链接精准 fetch + 按需 search\n按 As-Is/To-Be 核验, AI 禁填 decision"]
        R2{"人工确认冲突并批准 PRD/TD\n记录确认主体与版本, 写入 approved_at"}
        P1["[旁路 Outbox] ArtifactPublisher\non_spec_frozen: 仅授权目的地白名单摘要发 Wiki"]
        R3["按跨仓依赖拓扑派发单仓 Run"]
        R4["跨仓联调 & E2E 验收\n验收快照绑定 Git 提交 + 测试环境版本 + 变更回执"]
        R5{"prod 提单资格校验\n验收未过期 + 必需仓非草稿远端合入/发版就绪"}
        G_PROD["prod 外部变更门禁 (ticket_submit)\n审批记录主体 -> 原子提单 -> 按幂等键可查回执"]
        P2["[旁路 Outbox] ArtifactPublisher\non_delivery_accepted: 按谱系+版本号原地更新 Wiki + 刷新带 ACL 的 RAG"]
    end

    subgraph RUN["单仓内核状态机 (WorkflowEngine)"]
        S2W["Stage 2: Wave 并行编码 (默认不挂知识库)\n各 Task 写独立变更声明 -> 合入后确定性归并去重与冲突拦截"]
        S2O["Stage 2 离线检查\nBuild / Lint / 离线单测 / Diff 与静态安检"]
        G1{"ExternalChangeGate (test)\n存在有效外部变更声明?"}
        G2["af_inspect + af_plan\n产出 plan_id + Diff + 风险 + 预期版本"]
        G3["PAUSED_HITL\nkind = external_change_approval\n绑定 HEAD + 清单摘要 + 远端版本"]
        G4["direct_apply 执行临界区\n获隔离实例/取证租约 -> 写前落盘意图与 pending_apply_id -> af_apply"]
        S2E["Apply 后环境验证 + S2-PublishChange\n锚定外部变更清单摘要至 change-bundle.yaml"]
        S3["Stage 3: CR + 单测 + 审计 + 本仓验证\nS3-Fix/救火/reverify 均复核外部契约一致性"]
    end

    R1 --> R2
    R2 -. 显式授权时非阻塞触发 .-> P1
    R2 --> R3
    R3 --> S2W
    S2W --> S2O
    S2O --> G1
    G1 -- "否" --> S2E
    G1 -- "是" --> G2
    G2 -- "需审批" --> G3
    G2 -- "test 可逆低风险 (auto)" --> G4
    G3 -- "批准" --> G4
    G3 -- "驳回 (S2-Rework)" --> S2W
    G4 --> S2E
    S2E --> S3
    S3 --> R4
    R4 --> R5
    R5 -- "存在 prod 变更且资格满足" --> G_PROD
    R5 -- "无 prod 变更且交付完成" -. 非阻塞触发 .-> P2
    G_PROD -. 提单回执落盘后触发 .-> P2
```

### 3.7 外部变更执行与崩溃幂等对账时序

```mermaid
sequenceDiagram
    autonumber
    participant Engine as WorkflowEngine / RequirementController
    participant Store as agentforge.db / requirements.db
    participant Gate as ExternalChangeGate
    participant MCP as Standard MCP Provider
    participant User as 用户 (af ui / CLI)

    Engine->>Gate: 提交归并后的 external_changes 清单与当前 HEAD 摘要
    Gate->>MCP: af_inspect() + af_plan(change_spec)
    MCP-->>Gate: plan_id + Diff + risk + static_checks + reversible + expected_version + snapshot_ref

    alt 命中硬红线或重叠语义冲突
        Gate-->>Engine: 阻断并返回结构化错误签名
        Engine->>Engine: 触发 S2-Rework 或 ESCALATED
    else 需人工审批 (hitl)
        Gate->>Store: 持久化 change_plan (绑定 HEAD + 清单摘要 + expected_version)
        Engine->>Store: status = PAUSED_HITL (kind = external_change_approval)
        User->>Engine: 审查 Diff 后批准 (记录主体, 可选临时凭证)
        Engine->>Engine: 复核 HEAD 与清单摘要未变
        Engine->>MCP: af_inspect() 复核远端版本 == expected_version
    end

    Note over Engine,Store: 写入临界区 (写前落盘意图 + pending_apply_id + snapshot_ref)
    Engine->>Store: 写入 pending_apply_id, plan_id, expected_version, 状态 = APPLYING
    Engine->>MCP: af_apply(plan_id, mode, idempotency_key=pending_apply_id, expected_version)

    alt 执行成功
        MCP-->>Engine: receipt (snapshot_id + after_version 或 ticket_id + ticket_url)
        Engine->>Store: 记录 applied_changes 并清空 pending_apply_id
        Engine->>Engine: 推进 apply 后验证或交付
    else 超时 / 失败 / 中途进程崩溃
        Note over Engine,Store: 恢复/取消/重试前均先执行异步外部对账
        Engine->>MCP: af_get_apply_status(resource_ref, idempotency_key=pending_apply_id)
        alt 状态 = applied (已拿到原始回执)
            Engine->>Store: 补齐为 APPLIED 并清空 pending_apply_id
        else 状态 = not_found (确认未执行)
            Engine->>Store: 置为 FAILED_NOT_APPLIED, 允许按新预演重试
        else 状态 = partially_applied
            Engine->>MCP: af_rollback(snapshot_id, rollback_key, expected_current_version) [若可逆且版本匹配]
            Engine->>Store: 记为 ROLLBACK_DONE 或 PAUSED_HITL
        else 状态 = unknown (或临时凭证已失效)
            Engine->>Store: 保持待对账状态并暂停 PAUSED_HITL (保留原 idempotency_key 供重新授权对账)
        end
    end
```

### 3.8 产物回写 Outbox 状态机

```mermaid
stateDiagram-v2
    [*] --> PENDING: 显式授权的固定里程碑同事务入队\n按 (lineage_key, destination, artifact_type) 分配递增 pub_version
    PENDING --> SKIPPED: content_hash == published_hash (幂等跳过)
    PENDING --> BLOCKED_POLICY: 数据密级或目的地 ACL 校验未通过
    PENDING --> PUBLISHING: 领取可回收租约并执行同步
    PUBLISHING --> PUBLISHED: af_publish(expected_pub_version) 成功\n落盘 external_id + external_url + published_hash + pub_version
    PUBLISHING --> SUPERSEDED: 检测到更新的修订版本已取代本任务 (防 v1 覆盖 v2)
    PUBLISHING --> FAILED: 超时 / 限流 / 鉴权失败 (租约到期可被安全接管)\n绝不影响主交付状态
    FAILED --> PUBLISHING: af ui 退避重试 / UI 手动重试 / CLI publish-retry
    PUBLISHED --> PENDING: 新修订冻结 / 交付完成 / 工单回执补充\n生成更高 pub_version 与新 content_hash
```

---

## 4. 功能需求详细说明

### 4.1 REQ-EXT-01：统一 MCP Provider 配置、组织上限与代理收口

**需求描述**：
- 重构 `config/schema.py` 的 MCP 配置模型（移除旧版 `access: read_only | write`）：在组织层（`org-config.yaml`）注册标准 MCP Provider，声明传输方式（`stdio` / `http`）、可执行入口/地址、分职责凭证引用（查询 / 测试写入 / 生产提单 / 发布）、Operation 权限分类（`read` / `stateless` / `mutation`）、默认超时/限额与脱敏规则；**组织层声明构成不可突破的权限上限**。
- 在 `BusinessProject` 层声明项目绑定的逻辑资源实例（映射规范化物理目标、`test`/`prod` 参数、审批策略与发布目的地授权开关）。
- 单仓配置（`.agentforge/config.yaml`）与角色配置仅允许引用已授权资源并**进一步缩减**可用工具范围，禁止覆盖命令/地址或扩大权限。
- 按「入口 × 步骤 × 角色 × 读写模式」计算有效 MCP 授权集，并将有效权限与目标摘要纳入 `session_fingerprint`；恢复会话时复核当前组织撤权策略。
- Agent 侧首版统一由三家 CLI 按单次调用配置拉起同环境受信 `stdio` MCP Filtering Proxy；内核门禁与发布使用内置 MCP Client 直连上游。
- 在 Phase 1 冻结并验证「`claude-code` / `codex` / `agy` × Windows 11 / Docker Linux × 读写模式」支持矩阵；`af doctor` 通过无凭证本地 Mock 验证代理启动、允许工具调用、未授权工具拒绝、有效加载集合唯一性及进程退出。

**验收标准**：
- **AC-EXT-01-1**：同一外部系统仅注册 1 个 MCP Provider，即可按步骤分别暴露 `read`/`stateless` 子集给受信 Proxy，由内核 MCP Client 调用 `mutation` 工具。
- **AC-EXT-01-2**：配置出现废弃 `access` 字段、仓库尝试篡改 Provider 命令/地址、或尝试为任意 Agent 角色授权 `mutation` 工具时，校验器直接 Fail-Fast 报错。
- **AC-EXT-01-3**：在支持矩阵涵盖的三家 CLI 读写模式（含空绑定与会话恢复）下，有效加载集合仅包含授权 Proxy，无法列出或调用任何未授权工具；未验证通过或与企业受管配置冲突时明确阻断对应步骤。
- **AC-EXT-01-4**：未配置外部资源的项目自动短路跳过 Proxy 拉起、外部变更门禁与产物回写，零额外开销。

### 4.2 REQ-EXT-02：统一凭证隔离（`SecretBroker`）与环境变量白名单

**需求描述**：
- 抽取共享的静态明文凭证校验原语（下沉至 `config` 底层）与运行时凭证注入原语（`SecretBroker`），覆盖所有外部 MCP Provider（`stdio` env 与 `http` 认证 Header）；E2E 保留其前端 Dev Server 与测试进程的独立环境构造，复用底层校验原语。
- **Agent 子进程环境变量白名单**：`InvocationRunner` 拉起外部 CLI 子进程时不再透传宿主机全部 `os.environ`，改为显式白名单，确保外部测试写入、生产提单与产物发布凭证绝不出现在 Agent 进程环境或命令行参数中。
- 持久化配置、仓库文件与 SQLite 严禁包含明文密码、Token、Cookie、API Key 或带账号密码的 URL；临时审批凭证仅存当次执行内存，并注入 `Redactor(extra_secrets=...)` 确保全链路零残留。

**验收标准**：
- **AC-EXT-02-1**：向组织或项目配置写入敏感键或含明文密码的 URL 时，校验器与 API 直接拒绝保存。
- **AC-EXT-02-2**：自动化测试验证在 Agent 子进程内执行环境探测无法读取任何外部写/提单/发布凭证，且临时审批凭证在日志、`events.jsonl`、SQLite 与产物中零残留。
- **AC-EXT-02-3**：Proxy 返回的查询结果命中脱敏规则或临时密钥字面量时，在进入模型 Prompt 与日志前 100% 脱敏并截断。

### 4.3 REQ-EXT-03：只读上下文、无状态辅助与信源权威裁决

**需求描述**：
- **Stage 1（`R-Analyze`、`R-TD`）—— 知识库与外部现状核验主战场**：
  - 项目绑定只读资源时，内核自动注入极简检索触发协议与资源摘要（覆盖业务术语、历史设计动机、团队硬规范、关联历史方案，限制单步检索轮次），无需用户手写提示词。
  - **「人贴链接精准拉取 + AI 按需搜索」双通道**：建需求或审阅修订可直接贴入 Wiki 链接/文档 ID，解析为已绑定 Provider 内的 `doc_id` 经同一 ACL 校验后由 `af_kb_fetch` 精准精读；未显式指定时按需触发 `af_kb_search`。
- **信源分层与防 AI 伪造 L1**：
  - 严格执行 §3.3 的 As-Is / To-Be / 组织硬约束裁决规则；
  - 扩展 `DeliveryPlan`：`Clarification` 增加 `category: Literal["ambiguity", "source_conflict"]`、`conflict_sources: list[str]`，并由内核**强制清空/拒收模型自填的 `decision`**，仅允许通过人工审批接口写入 L1 裁决记录；
  - 新增 `external_references: list[ExternalReference]`，记录 `provider_id`、`doc_id`、`doc_version`、`title`、`usage`、`observed_at`、`verification_status`（`unverified` / `verified_match` / `drift_detected`）及所对照的代码提交或环境版本。
- **Stage 2（`S2-Task`、`S2-Rework`）—— 编码聚焦冻结规格，默认不挂知识库**：
  - `coder` / `fixer` / `testgen` **默认不挂载知识库 `read` MCP**，避免过期文档干扰已冻结的 PRD/TD；仅按需挂载授权的 `stateless` 工具（如机翻、术语校验），受超时与次数上限保护。
- **Stage 3（`S3-CR`、`S3-Triage`、`S3-Audit`）—— 排障按需检索**：
  - 允许 `reviewer` / `auditor` 调用只读工具核对 `test` 环境真实状态并在排障时按需检索排障手册与错误码规范。

**验收标准**：
- **AC-EXT-03-1**：Stage 1 支持人贴链接精准 `af_kb_fetch` 与 AI 按需 `af_kb_search`；产出的 `DeliveryPlan` 完整记录 `external_references` 及核验对象/状态；Stage 1 满足导出快照完整性与原仓只读核查，仓内只读步骤保持现有双层 Worktree 核对 100% 通过。
- **AC-EXT-03-2**：模型尝试自行填写 `Clarification.decision` 时被内核确定性拦截或清空；实质冲突必须由人工通过审批接口确认后方可通过冻结门禁。
- **AC-EXT-03-3**：Stage 2 编码步骤默认不挂载知识库工具，且无法触发任何外部持久化写入。

### 4.4 REQ-EXT-04：Wave 分 Task 外部变更声明与确定性归并

**需求描述**：
- 为避免 Wave 并行编码产生 Git 冲突，约定**每个 Task 写入各自独立的声明文件**（如 `.agentforge/external-changes/<task_id>.yaml`），在 `TaskItem` 中声明外部变更所有权与预期目标资源；SQL Migration 等已有仓库规范目录的产物按原目录落盘并在声明中引用路径。
- 每条变更声明包含：`change_id`、`resource_id`、`target_object`、`operation`、`change_type`、`payload_or_path`、`summary`、`req_ids`、`ac_refs`。
- 全部 Task 合入集成分支后，内核从候选 Git 提交**确定性重建并规范化归并**总清单至 `ChangeBundleArtifact.external_changes`：完全一致的声明自动去重；针对同一「物理目标 × 对象」存在不兼容变更的声明在进入任何 `af_plan`/`af_apply` 前确定性阻断。
- 跨仓共享同一外部对象时，首版指定单一写入仓并复用现有跨仓依赖顺序表达先后关系（如先建表、后开开关）。

**验收标准**：
- **AC-EXT-04-1**：同波次并行多个 Task 各自产出外部变更声明时零清单文件合并冲突，合入后由内核确定性归并并校验 `req_ids`、`ac_refs`、payload 路径与内容摘要。
- **AC-EXT-04-2**：两个 Task 对同一配置键或对象声明冲突目标值时，确定性阻断并返回清晰冲突定位，绝不静默覆盖。

### 4.5 REQ-EXT-05：外部变更门禁（`ExternalChangeGate`）与离线/环境验证解耦

**需求描述**：
- **解耦 Stage 2 离线检查与环境验证**：当存在待生效的 `external_changes` 时，Stage 2 先执行**离线检查**（Build / Lint / 离线单测 / Diff 与静态安检），再进入 `ExternalChangeGate (test)`；待外部变更生效后再执行依赖测试环境的验证检查（保持其阻断性），避免测试因缺少未生效配置/表字段卡死在门禁前。
- 复用 `PAUSED_HITL`，新增 `pause_context.kind = "external_change_approval"` 及专属批准/驳回路由。
- **强审批绑定**：审批记录绑定 `(requirement_revision, run_id, cycle, candidate_head_sha, manifest_digest, payload_digests, resource_target, expected_version)`；等待审批期间候选提交、清单摘要或远端版本任一变化，立即作废旧批准并重新预演。
- `S2-PublishChange` 冻结时，将归并后的外部变更清单及其引用文件摘要锚定进 `change-bundle.yaml`；在 `S3-Fix`、人工救火（`PENDING_REVERIFY`）、显式 `reverify` 与联调回派入口统一复核外部契约——只改代码且契约未变则继续原检查重验，外部契约变化则作废旧批准与下游证据重新走门禁。

**验收标准**：
- **AC-EXT-05-1**：包含环境依赖测试且存在待生效外部变更的 Run，不再死锁于离线检查，能正常抵达 `PAUSED_HITL(external_change_approval)` 并在批准生效后完成环境验证。
- **AC-EXT-05-2**：审批等待期发生远端漂移或本地提交变动时，旧批准确定性失效并刷新最新 Diff；用户驳回时进入 `S2-Rework`，重做后重新过门禁。
- **AC-EXT-05-3**：`S3-Fix`、人工救火或 `reverify` 改动外部变更文件时，确定性使旧批准与旧验收证据失效并强制重新审批生效。

### 4.6 REQ-EXT-06：隔离/租约保护、幂等回执对账与独立生产提单资格

**需求描述**：
- **`test` 环境取证窗口保护（`direct_apply`）**：
  - 首选按需求隔离的测试实例或命名空间；
  - 共享 `test` 环境确需自动写入时，由需求级协调者按规范化物理目标获取 Provider 租约，覆盖 `apply` 到本次仓内验证与跨仓/E2E 取证结束；将**实际受测目标、资源版本与变更回执摘要**绑定进 E2E 与验收快照，取证前后复核，租约丢失或漂移则判证据失效并要求重验。
- **`prod` 独立提单资格（`ticket_submit`）**：
  - 定义独立生产提单资格：绑定当前需求修订、有效且未过期的验收快照、受管变更摘要及各必需仓的目标分支；
  - 支持两种项目级可配置触发门槛（`prod_ticket_trigger`，默认 `on_pr_merged`）：
    - `on_pr_merged`（默认）：所有必需仓的**非草稿** PR 已合并至目标分支（或具备可核实的远端合并回执）后方可提单；
    - `on_pr_opened`（可选，适配审批周期较长的平台）：验收通过且所有必需仓已创建**非草稿** PR 后，允许提前提交带明确「待放行」状态的生产工单；
  - 无论何种模式，存在草稿 PR、缺失必需仓或验收快照已过期时均仅提供预演；审批记录可核验主体与批准摘要，提交前二次复核资格。
- **写前落盘 + 按幂等键对账 + 统一补偿规则**：
  - 进入 `APPLYING` 前持久化操作意图、`plan_id`、`expected_version`、幂等键 `pending_apply_id` 与可逆 `snapshot_ref`；执行时由 Provider 原子校验 `expected_version`；
  - 恢复、取消、再次执行前均先执行异步外部对账，调用 `af_get_apply_status(idempotency_key)` 精确区分 `applied` / `not_found` / `partially_applied` / `unknown`；`unknown` 或临时凭证失效时暂停并保留原键重新授权对账；
  - 对跨阶段回退、取消与部分失败定义同一套补偿规则：按受管变更摘要追踪生效态（不受新 `cycle` 遮蔽），可逆变更携带 `expected_current_version` 幂等回滚，发生漂移或不可逆时安全暂停交由环境负责人处置；
  - `revise` 创建修订版时逐条处置旧生产工单：待提交项暂停，已提交项由负责人明确保留、撤销或提增量单。

**验收标准**：
- **AC-EXT-06-1**：共享 `test` 环境在取证期间被外部或其他需求修改时，验收/E2E 快照校验确定性识别漂移并使该次证据失效，杜绝假阳性报告。
- **AC-EXT-06-2**：存在草稿 PR、缺失必需仓交付或验收证据已过期时，`prod` 仅允许预演，禁止提交生产工单。
- **AC-EXT-06-3**：模拟 `APPLYING` 窗口超时或崩溃后重启/取消，内核通过 `af_get_apply_status` 完成精确对账，绝不重复执行或重复提单。
- **AC-EXT-06-4**：可逆回滚严格校验 `expected_current_version`，远端漂移时拒绝盲回滚并安全暂停。

### 4.7 REQ-EXT-07：受控产物回写引擎（`ArtifactPublisher`）

**需求描述**：
- **显式授权与白名单内容边界**：
  - 按项目和目的地显式开启回写，默认仅导出经过批准的**白名单摘要字段**（需求标题、目标、需求/验收清单摘要、PR 链接、工单链接、验收结论）；原始 TD、附件、源码、日志、SQL 与原始接口响应须单独显式授权方可发布；
  - 发布前校验数据密级与目的地 ACL，不匹配或缺少分类时将任务置为 `BLOCKED_POLICY` 阻断；RAG 必须继承源文档 ACL 并记录需求谱系与修订版本。
- **双固定里程碑与同事务入队**：
  - `on_spec_frozen`（仅 `standard` 模式人工批准冻结时，与批准同事务写入 Outbox）：将规格白名单摘要发至授权 Wiki；
  - `on_delivery_accepted`（交付与必要 `prod` 提单回执落盘后入队）：原地更新正式版摘要并触发带 ACL 的 RAG 刷新。
- **需求谱系防覆盖与可回收租约**：
  - 在 Hub `requirements.db` 的 `external_publications` 表中，以 `(requirement_lineage_id, destination_id, artifact_type)` 为 `artifact_key` 并分配单调递增 `pub_version`；Provider 按 `expected_pub_version` 条件更新，旧修订迟到重试检测到更新版本时转为 `SUPERSEDED`，杜绝 `v1` 覆盖 `v2`；
  - `PUBLISHING` 状态绑定可回收领取租约，防止进程异常退出导致任务永久卡死。
- **CLI 与 Web 双载体故障隔离**：
  - `af ui` 常驻模式后台投递并指数退避重试；纯 CLI 短生命周期模式同步尽力等待短超时（默认 15s）后落盘退出，支持 `af ui` 扫描或 `af requirement publish-retry` 补跑；任何回写失败绝不影响主交付状态。

**验收标准**：
- **AC-EXT-07-1**：未经单独授权时，原始 TD、SQL、日志与源码片段绝不出现在发布至 Wiki/RAG 的内容中；目的地密级/ACL 不匹配时确定性阻断该任务。
- **AC-EXT-07-2**：需求经冻结、交付与 `revise` v2 多次发布，始终维护同一谱系页面且不会出现旧版重试覆盖新版；仅交付后刷新带 ACL 的 RAG 索引。
- **AC-EXT-07-3**：模拟知识库超时、鉴权失败或发布中途崩溃，主交付状态保持成功，租约超时后可自动/手动安全重试成功。

### 4.8 REQ-EXT-08：Web 控制台（`af ui`）与 CLI 交互体验

**需求描述**：
- **项目资源配置与发布授权面板**：展示从组织层继承的只读 Provider 上限，支持项目级绑定资源目标、审批策略、目的地发布开关/密级与一键连通性检测（零明文凭证）。
- **需求参考链接与信源冲突确认**：新建需求与审阅修订支持直接粘贴 Wiki 链接/文档 ID 供 Stage 1 精准精读；PRD 审阅区展示 `external_references`（核验对象与漂移标记），高亮 `category = "source_conflict"` 澄清项供人工拍板并记录确认主体。
- **外部变更审批卡片与预览**：按资源分组展示 Diff、风险等级、静态安检、绑定提交与远端版本；支持临时凭证单次输入、批准或驳回返工。
- **生产提单资格与工单汇总区**：清晰展示各必需仓交付与验收快照是否满足 `prod` 提单资格，集中展示自动创建的全部工单号、状态与审批链接。
- **知识库发布预览与同步状态条**：支持预览白名单发布摘要、查看 Wiki/RAG 同步状态与直达链接、以及失败或策略阻断后的排障与一键重试。
- **CLI 互通**：与 Web 共享双库状态与脱敏 `events.jsonl`，提供查看 Diff、审批、查看工单、发布状态与 `af requirement publish-retry` 命令。

**验收标准**：
- **AC-EXT-08-1**：研发、测试与 PM 可在 `af ui` 完成贴链接、冲突拍板、Diff 审批、提单资格核查、发布预览与失败重试，全程无需触碰配置文件。
- **AC-EXT-08-2**：CLI 与 Web 控制台对外部变更状态、工单链接与回写结果展示 100% 一致。

### 4.9 REQ-EXT-09：环境漂移观测证据与需求复盘联动

**需求描述**：
- 首版在仓内复用 `RootCause.ENVIRONMENT_FAILURE`、在跨仓复用 `IntegrationTriagePayload(classification="environment")`，**统一扩展结构化外部状态观测证据**（预期目标与版本、实际观测结果、关联变更回执、失败检查项与责任归属），由仓内与跨仓共享同一取证定义：
  - 缺少观测时标为待确认，避免盲目归因；
  - 存在明确漂移观测证据时暂停流程并引导重验或进入授权变更流程，**避免误派代码修复**。
- 需求级复盘（`reviews/`）统一采集外部变更预演/执行/补偿记录、过期知识库引用统计、环境漂移事件与发布结果，辅助产出治理规则与角色配置优化建议。

**验收标准**：
- **AC-EXT-09-1**：Stage 3 或跨仓 E2E 因受管外部环境与预期版本不一致失败时，产出的结构化观测证据准确标明目标、预期版本与实测偏差，并阻断误派代码修复。
- **AC-EXT-09-2**：需求复盘报告完整包含外部变更摘要、环境漂移归因与过期知识库统计。

---

## 5. 安全红线、架构守卫与非功能性需求

### 5.1 核心安全红线

1. **组织权限上限与进程隔离红线**：仓库/角色层只可缩权不可扩权；外部写/提单/发布凭证严禁进入 Agent 子进程环境；三家 CLI 经受信 `stdio` Proxy 物理隔离未授权工具。
2. **不可信上下文与防自批红线**：外部知识库与运行态数据一律带 `reference_only` 标记并脱敏截断；AI 严禁自填 `Clarification.decision`。
3. **证据绑定与零盲写红线**：审批绑定 HEAD、清单摘要与远端版本；`af_apply` 原子校验 `expected_version`；`af_rollback` 必验 `expected_current_version`；取证期环境漂移使验收快照失效；`prod` 仅在满足独立提单资格后提单，严禁直连写生产。
4. **发布最小暴露红线**：Wiki/RAG 默认仅导出白名单摘要并校验密级与 ACL，严禁静默外泄内部技术细节。
5. **凭证零落盘与幂等对账红线**：任何密钥严禁落盘；所有写入执行前必落盘 `pending_apply_id` 并通过 `af_get_apply_status` 精确对账。

### 5.2 架构分层与代码体积守卫约束

遵循 [test_architecture_guardrails.py](file:///D:/code/AgentForge/tests/unit/test_architecture_guardrails.py)：
- **按依赖方向分层落位**（避免单一 `external/` 包混杂底层传输与上层需求编排）：
  - `config` 层承担静态 schema 与非敏感资源/明文校验原语；
  - 底层运行时包承担 MCP 协议传输（`stdio` / Streamable HTTP）、受信 Proxy、凭证注入与跨平台进程生命周期；
  - Run 域与 Hub 域各自负责本域的门禁、协调、租约与持久化（`agentforge.db` / `requirements.db`）。
- 新增顶层包前必须先在 `test_architecture_guardrails.py` 登记禁止依赖规则；新增生产源码文件严格 `<= 500` 行，接入 `stage2.py`、`stage3.py`、`controller.py` 等已达历史预算上限的文件前，须先拆分既有逻辑腾出空间。

### 5.3 非功能性需求

| 维度 | 要求 |
| --- | --- |
| **纯净模式零开销** | 未配置外部资源的项目自动短路跳过 Proxy 拉起、外部变更门禁与产物回写，零额外耗时与表写入。 |
| **跨平台一致运行** | Windows 11 原生（可直接执行入口 + Job Object）与 Docker Linux amd64（镜像内路径 + POSIX PGID）下，Proxy 与上游 MCP 子进程退出、超时、取消、崩溃均能完整回收后代进程。 |
| **超时与熔断** | 所有外部 MCP 调用均受独立超时控制（默认 `read`/`stateless` <= 15s、`af_inspect`/`af_plan` <= 30s、`af_apply`/`af_publish` <= 60s），Proxy 强制执行单步调用次数限额，Outbox 失败支持退避重试与租约接管。 |
| **全链路审计** | 每次外部变更的发起主体、审批主体、绑定提交与清单摘要、远端版本、Diff 摘要、执行模式、工单回执、补偿记录与发布记录均脱敏写入 `events.jsonl` 与对应 SQLite 审计表。 |

---

## 6. 落地交付策略（内核全量协议一次成型 · Provider 并行接入）

由于内核完全与具体厂商解耦且采用统一标准 MCP 协议，**不再人为拆碎品类做多期阉割**；内核侧一次性完整落地全部 `REQ-EXT-01 ~ REQ-EXT-09` 协议能力（可按两批合入主干以保持测试回归清晰），并配套全品类离线 Mock MCP Server 完成端到端验收；公司内部真实 MCP Provider 与内核并行封装、按就绪顺序即插即用：

| 集成批次 | 交付范围 | 验收与集成方式 |
| --- | --- | --- |
| **Batch 1：安全底座 + 上下文/无状态 + 产物回写全量协议** | `REQ-EXT-01`、`REQ-EXT-02`、`REQ-EXT-03`、`REQ-EXT-07`：组织上限配置、Agent 环境变量白名单、同环境受信 `stdio` Proxy、三家 CLI 支持矩阵实测探针、全套只读/无状态上下文与信源防伪造裁决，以及 Wiki + RAG + Git-Docs 白名单摘要发布 Outbox 与 CLI/Web 同步重试。 | 配套知识库/只读查询/Wiki/RAG 离线 Mock Server，全量通过非 `live` 单元测试、架构守卫与三家 CLI 探针矩阵。 |
| **Batch 2：外部变更门禁 + 双环境执行 + 完整 Web/CLI + 漂移归因与复盘** | `REQ-EXT-04`、`REQ-EXT-05`、`REQ-EXT-06`、`REQ-EXT-08`、`REQ-EXT-09`：Wave 分 Task 声明与归并（覆盖 SQL Migration、配置、权限、词条统一契约）、离线/环境检查解耦、`test direct_apply`（租约/快照绑定/回滚/幂等对账）、`prod ticket_submit`（独立提单资格校验）、全量 `af ui` 控制台面板、统一环境漂移观测证据与复盘联动。 | 配套 DB/配置中心/权限/工单平台离线 Mock Server，覆盖崩溃对账、远端漂移拦截、草稿 PR 拦截、跨阶段回退与 `revise` v2 全场景回归测试。 |
| **内部 Provider 并行滚动接入** | 团队按标准 MCP 契约并行封装内部系统（DB、配置中心、Wiki/RAG、权限/翻译、DBA/发布工单平台）。 | 每完成一个内部 MCP Server，仅需在组织层 `org-config.yaml` 注册与项目绑定即可直接启用，零修改内核源码。 |

---

## 7. 移交 TD-AF-004 阶段决策清单

以下具体实现细节留待 `TD-AF-004` 阶段冻结：

1. **三家 CLI 支持矩阵与 `stdio` Proxy 生命周期设计**：冻结 `claude-code` / `codex` / `agy` 在 Windows 11 与 Docker Linux 下的版本基线、受信 `stdio` Proxy 启动入口、Agent 环境变量白名单、企业受管配置冲突探测，以及正常退出/超时/取消/崩溃/持管道回收测试用例。
2. **标准 MCP 契约精确 JSON Schema**：冻结 `af_kb_search`、`af_kb_fetch`、`af_inspect`、`af_plan`、`af_apply`、`af_get_apply_status`、`af_rollback`、`af_publish` 及可选租约接口的入参、出参、错误码与版本字段规范。
3. **分层包结构与双库建表 DDL**：冻结架构守卫新增包依赖规则、单仓 `agentforge.db`（`external_change_plans` / `external_applied_changes`）与 Hub `requirements.db`（`external_prod_changes` / `external_publications`）完整表结构、索引、`ReviewDatabase` 冻结快照扩展与 `session_fingerprint` 计算规则。
4. **Stage 2 离线/环境检查配置与 Wave 归并规则**：明确项目配置中如何区分离线检查与环境依赖检查、分 Task 声明文件命名与规范化冲突判定算法，以及 `S3-Fix` / 人工救火 / `reverify` / `revise` 的统一外部契约复核流程。
5. **全品类离线 Mock Server 验收套件**：内核首版暂不绑定具体内部厂商实现，随内核提供全品类无凭证本地 Mock MCP Server（覆盖知识库/Wiki/RAG/Git-Docs、DB/SQL、配置中心、权限/翻译及工单平台），纳入非 `live` 自动化回归测试并作为团队后续封装真实内部 MCP Server 的参考实现。
