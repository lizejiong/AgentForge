# AgentForge 产品需求文档（PRD）

> **当前实现演进说明**：本文档保留 `v1.2.4` 冻结基线（单仓核心引擎设计）。当前代码已将原单仓 Stage 1 升级为统一的单仓/多仓需求交付中心（`src/agentforge/requirements/`），顶层 CLI 入口已收口为 `af requirement ...` 与 `af ui`（不再提供独立顶层 `af run`/`implement`/`verify` 命令），并新增了复盘自进化（`src/agentforge/reviews/`）与 `agy` 适配器。最新入口与架构约定请以 [README.md](../README.md) 和 [AGENTS.md](../AGENTS.md) 为准。

| 属性 | 内容 |
| --- | --- |
| **文档编号** | `PRD-AF-001` |
| **产品名称** | **AgentForge** |
| **版本** | `v1.2.4` |
| **状态** | 已冻结（Frozen，进入 TD） |
| **产品定位** | 开源的、协议驱动的 AI 原生软件工程平台 |
| **核心架构范式** | **全量非原生 Agent（外部 Coding Agent）+ 确定性工程引擎（AgentForge Kernel）** |
| **技术约束** | 本文档与实现语言解耦，具体选型留到 TD 阶段决定 |

### 修订记录

| 版本 | 主要变更 |
| --- | --- |
| `v1.1.0` | 对齐三阶段细化主链路；全量非原生 Agent + 确定性引擎；会话边界规范。 |
| `v1.2.0` | 吸收独立评审意见：逐波次合并到专属集成分支；只读节点使用临时用后即焚 Worktree；补齐 Stage 3 闭环（局部复审、测试失败分诊、轻量 Scope Guard）；明确回退时的 Git 规则；`--lite` 直接跳过 Stage 1；增加 Worktree 依赖引导；合并 Mock 与轻量测试；V1 聚焦 Claude Code + Codex；`iterate` 不在 V1 范围内；去掉 AI 双写与文件内校验码；明确人工修改产物的约定。 |
| `v1.2.1` | 吸收二轮评审意见：区分送验提交与最终受验提交（归档报告提交不触发循环重验）；明确 Git 合并与 Checkpoint 落盘崩溃窗口的幂等恢复验收；收紧 V1 只读隔离边界与事后核对；准出报告明确说明“这次查了什么”并按入口区分结论和追溯口径；测试写入安检改为按测试文件模式匹配兼容同目录测试；随分支交付自包含最小测试证据。 |
| `v1.2.2` | 最终极简收口并冻结：Stage 3 测试改动安检复用测试防退化检查；收紧报告归档免重验措辞（仅限报告文件本身）；报告首页拆分为“本次检查”和“本次结果”两行以如实反映成功或失败。 |
| `v1.2.3` | 同步 TD 范围微调：V1 增加单机本地 Web 控制台（`ui` 命令，仅本机监听、与 CLI 共用执行器），V3 聚焦团队协同服务端部署与效能统计。 |
| `v1.2.4` | 吸收实现前文档评审意见：对齐 Stage 2 波内“先完成先合并”规则（保留同波已合入成果，有失败则阻断下一波与整次准出）；明确测试证据不足时允许“测试命令通过 + 需求标 `Unverifiable`”并阻断必选 AC 准出与给出补配指引；重申审批草稿在中断与重复 `resume` 时无损保留，以及人工救火提交必须复验原失败检查。 |

---

## 目录

1. [产品概述与愿景](#1-产品概述与愿景)
2. [目标用户与核心场景](#2-目标用户与核心场景)
3. [总体架构与核心概念](#3-总体架构与核心概念)
4. [三大核心阶段功能需求](#4-三大核心阶段功能需求)
5. [统一工程协议](#5-统一工程协议)
6. [工程内核（AgentForge Kernel）需求](#6-工程内核agentforge-kernel需求)
7. [人机协同、交互与存储规范](#7-人机协同交互与存储规范)
8. [非功能性需求](#8-非功能性需求)
9. [版本规划](#9-版本规划)
10. [成功指标与风险](#10-成功指标与风险)
11. [移交 TD 阶段决策清单](#11-移交-td-阶段决策清单)

---

## 1. 产品概述与愿景

### 1.1 背景与痛点

Claude Code、Codex 这类 Coding Agent 已经很擅长理解和修改代码，但放到团队的真实交付里，仍有几处明显缺口：

1. **缺少端到端的工程流程**：从“规格冻结 → 仓库基线检查 → 任务规划 → 隔离开发 → 变更门禁 → 独立审查和实跑测试 → 审计准出”，没有一条标准化流水线。
2. **过程不透明，质量缺乏实证**：改代码之前没有确认基线是否健康，改完之后常常只靠 Agent 自己说“测过了”，没有可复现的构建和测试证据。
3. **中断后无法恢复，返工成本高**：长任务中途失败时，没有步骤级的断点续跑，也没有根因归因和受控回退。
4. **产物散落，无法追溯**：需求决策、设计、任务、代码变更和验证证据混在聊天记录里，无法沉淀为可版本化、可审计的工程资产。

### 1.2 产品定位与核心目标

**AgentForge 不自研 LLM 对话循环，也不自研 Coding Agent。** 它以**确定性工程引擎 + 统一工程协议**为底座，调度成熟的外部 Coding Agent 执行三阶段标准化研发流程，把需求转化为经过实证验证、可全链路追溯的交付成果。

| 核心目标 | 能力定义 |
| --- | --- |
| **流程可编排** | 三个标准阶段既能全链路串联，也能单独运行；另提供面向小改动的 `--lite` 快车模式。 |
| **Agent 可替换** | 所有 AI 步骤都通过统一适配器调用外部 Coding Agent，切换或混用 Agent（例如一个写代码、另一个做审查）时不需要改流程。 |
| **协议可扩展** | 阶段之间通过版本化、Schema 优先的文件契约交接（规格包 → 变更包 → 准出包）。 |
| **执行可恢复** | 持久化状态机加步骤级 Checkpoint，任意中断后都可以 `resume`。 |
| **产物可追溯** | 需求 → 设计 → 任务 → Commit → 审查和测试证据 → 准出结论，正反向都能追溯。 |
| **质量可验证** | Plan Gate、Diff Gate、Scope Guard 和准出审计层层把关；所有测试由确定性引擎实跑并采集证据。 |

### 1.3 核心设计原则

1. **二元极简架构**：系统里只有两种角色：外部 Coding Agent 负责所有需要 AI 的工作，确定性引擎负责状态、门禁、隔离、命令执行和归档。不需要第二套 AI 运行时，也不需要额外配置模型 API Key。
2. **粗粒度调用 + 文件契约**：每次调用外部 Agent 都完成一个完整目标，并按模板把结构化结果落盘；引擎随即做 Schema 校验，不通过就把具体错误回传给 Agent 修正。
3. **强约定、少配置**：面向内部真实交付，把最佳实践固化成默认流程，不做通用编排 DSL。
4. **立足存量仓库（Brownfield-First）**：只服务已有代码库，或已经用标准脚手架初始化过的仓库。
5. **固定三阶段，契约做深**：Stage 1 产出**规格包**，Stage 2 产出**变更包**，Stage 3 产出**准出包**。
6. **不碰用户的原分支**：所有改动都发生在本次需求专属的集成分支和临时 Worktree 里，最终是否合并由人决定。
7. **Git 友好的双轨存储**：交付产物落盘到集成分支上做版本管理；运行态数据存放在本地独立目录，并加入 `.gitignore`。

### 1.4 范围边界与非目标

- **不自研 LLM 网关或原生 Agent 循环**：模型接入、代码检索、上下文压缩和工具调用全部复用外部 Coding Agent。
- **不做通用可配置平台**：不提供自定义 Stage 编排、复杂 RBAC 或条件规则引擎。
- **不做空仓库 0→1 脚手架生成**：从零生成的项目结构太随机，工程上不可控。
- **不面向插件生态或第三方开发者运营**。
- **V1 不做增量迭代引擎（`iterate`）**：不做“改需求后自动分析影响范围、只重跑受影响任务”。V1 里需求变更的处理方式是：如果还在暂停审阅中，直接改当前产物；如果已经交付，合入后新开一次 `run`。V2 是否要做，后续再评估。
- **V1 不提供 Web 控制台和服务端调度**。
- **不包含生产部署（CD）和线上运维**：交付止于“已通过准出、可以合并的分支与验证报告”。

---

## 2. 目标用户与核心场景

### 2.1 目标用户

| 角色 | 特征 | 诉求 |
| --- | --- | --- |
| **一线工程师（V1 首要用户）** | 在已有仓库里日常使用 Claude Code 或 Codex | 一条命令就能把需求沉淀成规格、安全地并行开发，并自动完成 CR、测试和准出。 |
| **Tech Lead / 团队负责人** | 关注架构一致性、基线健康和变更可审计 | 把团队流程固化成标准门禁，每条验收标准都有实跑证据。 |

### 2.2 核心场景

1. **存量仓库上的中大型功能交付（标准模式，旗舰场景）**：Stage 1 → Stage 2 → Stage 3 全链路。
2. **修 Bug 或小改动（`--lite` 快车模式）**：跳过 Stage 1，不写 PRD 也不写 TD；用户给一段描述（可以快速澄清几个关键问题），系统直接进入 Stage 2 做轻量计划和编码，再进入 Stage 3 做 CR 和自动化测试。
3. **单阶段独立运行**：
   - 只跑 Stage 1（`design`）：只产出规格包；
   - 只跑 Stage 2（`implement`）：可以接入规格包，也可以直接接入一份**手写的技术方案或改动说明**（用户方案已经明确、不想再让 AI 写 PRD/TD 的情况）；
   - 只跑 Stage 3（`verify`）：对任意现有分支做 CR、补测试和实跑验证。
4. **CR 修复闭环与分级回退**：局部缺陷在 Stage 3 内部修完；设计层面的缺陷回退到 Stage 1；需求有歧义时暂停，交给人决定。
5. **异构 Agent 协同**：例如 Claude Code 负责写 TD 和代码，Codex 负责验证 TD 和做 Code Review。

---

## 3. 总体架构与核心概念

### 3.1 分层架构

```mermaid
flowchart TD
    subgraph L1["交互层"]
        CLI["本地 CLI (V1)"]
        Web["轻量 Web 看板 (V3)"]
    end

    subgraph L2["三阶段与门禁编排层"]
        S1["Stage 1 需求与设计 (规格包)"]
        S2["Stage 2 代码实现 (变更包)"]
        S3["Stage 3 质量验证 (准出包)"]
        S1 -- "SpecBundle" --> S2
        S2 -- "ChangeBundle" --> S3
    end

    subgraph L3["AgentForge Kernel (确定性引擎)"]
        K1["状态机与 Checkpoint"]
        K2["文件契约与门禁校验"]
        K3["上下文打包与会话管理"]
        K4["Git 集成分支 / Worktree / 命令运行器"]
        K5["外部 Agent 适配器"]
        K6["阶段安全边界"]
    end

    subgraph L4["外部执行生态"]
        A1["Claude Code / Codex (V1)"]
        A2["OpenCode / 远端 A2A Agent (后续)"]
        E1["本地 Git Worktree (V1)"]
        E2["容器 / 云端沙箱 (V2)"]
    end

    L1 --> L2
    L2 <--> L3
    K5 --> A1
    K5 --> A2
    K4 --> E1
    K4 --> E2
```

### 3.2 二元执行模型

| 角色 | 职责 |
| --- | --- |
| **确定性引擎（不含 AI）** | 状态机、Checkpoint、Schema 与校验码检查、Task DAG 环检测和文件冲突检测、Git 集成分支与 Worktree 管理、依赖引导、构建 / Lint / 测试 / E2E 实跑与退出码采集、Scope Guard、门禁裁决、熔断计数、HITL 交互。 |
| **外部 Coding Agent** | 所有需要 AI 理解和创作的步骤，分两种运行模式：<br>① **只读模式**：运行在临时用后即焚的 Worktree 中，只能读代码，结果写到指定的输出目录（见 3.4）；<br>② **读写模式**：只能在分配给它的任务 Worktree 内读写代码。 |

### 3.3 Git 分支与 Worktree 模型

**铁律：全程不修改用户的原分支（如 `main`），也不修改用户的主工作目录。**

| 对象 | 说明 |
| --- | --- |
| `base_commit_sha` | 启动 run 时原分支 HEAD 的快照，作为本次 run 不可变的起点。所有 Diff Gate 都以它为左边界计算总改动。 |
| **集成分支 `af/<run-slug>`** | 启动 run 时从 `base_commit_sha` 切出，并检出到独立目录 `.agentforge/worktrees/<run-slug>/integration`。所有阶段的产物和代码都提交到这条分支。 |
| **任务 Worktree（读写）** | Stage 2 的每个任务、Stage 3 的修复和补测，各自从**当前最新的**集成分支 HEAD 开出临时 Worktree，完成后合回集成分支并删除。 |
| **只读临时 Worktree** | 只读步骤从集成分支 HEAD 用 `--detach` 方式开出，用完即删，不会合回任何分支。 |
| **最终交付** | 准出后由用户决定把 `af/<run-slug>` 合入原分支，或推送后提 PR。 |

**波内先完先合、逐波次推进（Wave-by-Wave Progression）**：Stage 2 按 Task DAG 分波次执行。同一波次内的任务各自自检通过后立即按串行顺序合入集成分支（保留已成功任务的成果，不因同波其他任务失败而回滚或重跑）；若同波有任一任务失败，已合入成果予以保留，但**下一波不得启动，整次需求也不能准出**；只有当前波次全部任务通过并合入后，下一波才从合并后的最新 HEAD 开 Worktree，确保有依赖关系的任务一定能拿到前置任务写好的代码。

**回退时的 Git 规则**：
- **不丢弃已经写好的代码**：任何回退都在 `af/<run-slug>` 上**增量修补**，不会重置回 `base_commit_sha`。
- 从 Stage 3 回退到 Stage 2：只针对受影响的任务新开修复 Worktree 处理。
- 从 Stage 2/3 回退到 Stage 1：在集成分支上修订 `spec/*` 并重新冻结，然后基于集成分支当前代码重新规划**补充任务**。
- `.agentforge/runs/<run-slug>/spec/*` 对 Stage 2 和 Stage 3 的所有 Agent 都是**只读受保护路径**，只有 Kernel 能提交。

### 3.4 只读步骤的物理隔离与边界

只读步骤包括：构建需求上下文、起草 PRD、生成 TD、验证 TD、设计任务计划、Code Review、复审、测试失败分诊、审计。这些步骤统一按下面的方式执行：

1. **启动前权限预检**：引擎启动只读步骤前，先核验外部 Agent 适配器能否落实只读 / 限权参数（具体参数在 TD 阶段确定），并且**不透传任何带写操作的 MCP 工具**；如果当前 CLI 版本能力不足，**直接阻断暂停，不静默降级为读写模式**；
2. **临时 detached Worktree（不挂可写依赖软链）**：从集成分支 HEAD 开一个临时 detached Worktree 作为工作目录；只读步骤不做可写依赖软链（避免通过软链反向污染主目录的 `node_modules`、`.venv` 等共享依赖）；
3. **产物独立输出**：Agent 的产物写入引擎指定的输出目录（不在业务代码树内），由引擎校验后提交到集成分支；
4. **用后即删 + 事后核对**：步骤结束后删除临时 Worktree，并立即核对**用户主工作目录状态、原分支引用与集成分支 HEAD 未发生意外变更**；一旦检测到异常变动，立即暂停并提示人工排查。

> **V1 的适用前提与信任边界**：V1 面向**受信任的本地仓库和官方 Agent CLI**，上述机制用于防止 AI 误改业务代码（能阻止对检出副本的写入影响集成分支，并检测原工作目录与受保护分支引用的意外变动），不提供进程级强沙箱（临时 Worktree 仍与主仓库共享 `.git/` 元数据）；容器级强隔离在 V2 提供。

### 3.5 会话边界与复用策略

**四条铁律**：
1. **跨阶段必须新开会话**：下游只读取上游冻结的产物包，不继承聊天历史。
2. **“写”和“审 / 验”必须分开会话**：验证、Code Review、复审、分诊、审计都在全新的只读会话里进行。
3. **同一目标的修订和局部自愈复用原会话**：同一份产物被打回修订、校验失败后的自愈、同一 Worktree 内的编译或测试修复，都优先复用原 `session_id`。
4. **并行任务各自独占会话**。

| 阶段 | 会话槽位 | 策略 | 覆盖步骤 |
| --- | --- | --- | --- |
| Stage 1 | `S1-PRD` | 新开，同目标复用 | 构建需求上下文 + 生成澄清问题 → 起草 PRD → PRD 打回修订 |
| Stage 1 | `S1-TD` | 新开，同目标复用 | 生成 TD → 验证未通过或审批打回后修订 |
| Stage 1 | `S1-TD-Verify[k]` | 每次新开（只读） | 验证 TD |
| Stage 2 | `S2-Plan` | 新开，同目标复用 | 设计实施计划和 Task DAG → Plan Gate 打回后修订 |
| Stage 2 | `S2-Task[i]` | 每个任务新开，合并前的自愈复用 | 写代码，以及合并前在同一 Worktree 内的自检修复 |
| Stage 2 | `S2-Merge[m]` | 按需新开 | 解决合并冲突 |
| Stage 2 | `S2-Rework[j]` | 每次新开 | 任务合并后被 BASIC 检查或 Diff Gate 打回：基于最新集成分支开新 Worktree 修复 |
| Stage 3 | `S3-CR` | 新开（只读） | Code Review |
| Stage 3 | `S3-Fix[r]` | 每轮新开（读写），同轮复用 | 修复 Finding 或分诊判定的生产代码缺陷 |
| Stage 3 | `S3-ReReview[r]` | 每轮新开（只读） | 只复审本轮修复的 Diff 和对应的 Finding |
| Stage 3 | `S3-TestGen` | 新开，同目标复用 | 生成测试用例（包括按需编写的 E2E 脚本），以及分诊判定为测试代码缺陷后的修正 |
| Stage 3 | `S3-Triage[t]` | 每次新开（只读） | 测试失败根因分诊 |
| Stage 3 | `S3-Audit` | 新开（只读） | 审计与准出报告 |

**降级规则**：如果适配器不支持续聊，或者会话已经失效（例如目录已删除、上下文超限、换机运行），就自动改为“新开会话，并注入最新产物和报错摘要”。**协议的正确性始终以落盘文件为准，会话复用只是为了提速和降低成本。**

**中断与恢复规则（`resume`）**：
- **节点之间或等待审批时中断**（关终端、休眠等）：已完成的节点产物、Git 提交和 `session_id` 均已落盘；处于审批暂停态（如用户已修改 `prd.md`、`td.md` 或 `tasks.yaml` 草稿尚未批准）时，中断后连续多次执行 `resume` 都必须保留用户草稿修改、绝不误清，且批准离开门禁前仍会重新执行完整校验；已完成节点和已合并任务绝不重跑。
- **外部 Agent 运行中途被强行中断**（Ctrl+C、断网、进程崩溃、超时）：适配器在流式输出中尽早采集并落盘 `session_id`；`resume` 时对停留在 `RUNNING` 状态的节点分级处理：
  - **只读步骤**（文档、规划、Review、分诊等）：如果已拿到有效 `session_id` 且续聊成功，则继续补完产物；否则直接新开会话重跑该步骤。
  - **写代码步骤**（Task 临时 Worktree）：直接删除未合并的半截临时 Worktree，基于集成分支最新 HEAD 重新开干净的 Worktree，新开会话重跑该单个 Task（同波次已完成并合并的其他 Task 不重跑）。
- **合并与落盘之间的崩溃窗口（幂等验收要求）**：如果某个任务已经合入集成分支，但引擎在写入 Checkpoint 之前强制退出，随后**连续执行两次 `resume`** 必须保证幂等——只保留一次合并、不再调用 Agent 重跑该任务、尚未完成的后续门禁仍会照常执行。如果 Git 历史与状态记录无法核对（例如分支被手工改写），不得盲目继续，必须暂停并明确告知用户需要确认的内容（具体持久化与对账实现留给 TD）。

### 3.6 核心概念

| 概念 | 标识 | 定义 |
| --- | --- | --- |
| 运行实例 | `WorkflowRun` | 一次执行，带有唯一 `run_id` 和 `run-slug`。 |
| 规格包 | `SpecBundle` | Stage 1 冻结的交付物（标准模式），或由 `implement` 导入的手写方案经自动封装后的结果。 |
| 仓库基线 | `RepoBaseline` | `base_commit_sha` 以及基线构建 / 测试的健康状态。 |
| 任务图 | `TaskDAG` | Stage 2 的实施计划与依赖关系（`tasks.yaml`）。 |
| 变更包 | `ChangeBundle` | Stage 2 冻结的交付物：集成分支 HEAD、各任务的执行记录以及变更摘要。 |
| 审查发现项 | `Finding` | Code Review 产出的结构化问题，包含严重度、位置、根因和处置状态。 |
| 验收标准来源 | `ac_source` | 规格包中声明的 AC 读取位置：标准模式读 `prd.md`，`--lite` 和手写方案读 `tasks.yaml`。 |

### 3.7 端到端状态流转

```mermaid
stateDiagram-v2
    [*] --> Init
    Init --> S1: 标准模式 / design
    Init --> S2: --lite / implement
    Init --> S3: verify

    state "Stage 1 需求与设计" as S1 {
        [*] --> ReqContext
        ReqContext --> Clarify
        Clarify --> DraftPRD
        DraftPRD --> ApprovePRD
        ApprovePRD --> DraftPRD: 打回
        ApprovePRD --> GenTD
        GenTD --> VerifyTD
        VerifyTD --> GenTD: 未通过
        VerifyTD --> ApproveTD
        ApproveTD --> GenTD: 打回
        ApproveTD --> PublishSpec
        PublishSpec --> [*]
    }

    state "Stage 2 代码实现" as S2 {
        [*] --> IngestSpec
        IngestSpec --> Baseline
        Baseline --> PlanDAG
        PlanDAG --> PlanGate
        PlanGate --> PlanDAG: 打回
        PlanGate --> WaveCoding
        WaveCoding --> WaveMerge: 单任务自检通过即合入
        WaveMerge --> WaveCoding: 本波全部合入且还有下一波
        WaveMerge --> BasicCheck: 全部波次完成
        BasicCheck --> Rework: 未通过
        Rework --> BasicCheck
        BasicCheck --> DiffGate
        DiffGate --> Rework: 未通过
        DiffGate --> PublishChange
        PublishChange --> [*]
    }

    state "Stage 3 质量验证" as S3 {
        [*] --> FreezeRules
        FreezeRules --> CodeReview
        CodeReview --> FixFinding: 有需修复的 Finding
        CodeReview --> GenTests: 无需修复
        FixFinding --> ScopeCheck
        ScopeCheck --> ReReview
        ReReview --> FixFinding: 未关闭
        ReReview --> GenTests: 已关闭
        GenTests --> TestScope
        TestScope --> AutoTests
        AutoTests --> Triage: 失败
        AutoTests --> OptE2E: 通过
        OptE2E --> Triage: 失败
        Triage --> GenTests: 测试代码缺陷
        Triage --> FixFinding: 生产代码缺陷
        OptE2E --> Audit: 通过或不适用
        Audit --> [*]
    }

    S1 --> S2: SpecBundle
    S2 --> S3: ChangeBundle
    S3 --> Delivered: 准出通过
    S2 --> S1: 设计矛盾回退
    S3 --> S2: 大范围实现缺陷回退
    S3 --> S1: 设计缺陷回退
    S1 --> Escalated: 超限 / 歧义 / 人工终止
    S2 --> Escalated: 基线损坏 / 超限 / 冲突无法解决
    S3 --> Escalated: 歧义 / 超限
    Escalated --> S1: 人工处理后 resume
    Escalated --> S2: 人工处理后 resume
    Escalated --> S3: 人工处理后 resume
    Escalated --> Aborted: 人工终止
    Delivered --> [*]
    Aborted --> [*]
```

> 常规的审批等待（`Paused_HITL`）属于各个门禁节点的内部状态，与异常升级（`Escalated`）是两回事。

---

## 4. 三大核心阶段功能需求

### 4.1 Stage 1：需求与设计（产出规格包）

**主链路**：`构建需求上下文 → 澄清与决策 → 起草 PRD → 审批 PRD → 生成 TD → 验证 TD → 审批 TD → 发布规格`

**输入**：目标 Git 仓库（必须非空，空仓库直接报错并提示先初始化脚手架）、需求描述；可选输入：`CLAUDE.md`、`AGENTS.md` 等仓库约定文件。

| 编号 | 节点 | 执行者 | 说明 |
| --- | --- | --- | --- |
| `FR-S1-01` | 构建需求上下文 | 引擎 + Agent（只读，`S1-PRD`） | 一次调用同时产出 `repo-context.md` 和 `questions.yaml`。`questions.yaml` 中每个问题都带有 `recommended_option`。 |
| `FR-S1-02` | 澄清与决策 | 引擎（CLI 交互） | CLI 渲染问题，由用户选择后生成 `decisions.yaml`。`auto` 模式下自动采用推荐选项；只有被标记为 `blocker` 且没有推荐选项的问题才会暂停。 |
| `FR-S1-03` | 起草 PRD | Agent（`S1-PRD` 复用） | 产出 `prd.md`，包含目标与非目标、场景、带编号的验收标准（`REQ-*` / `AC-*`）以及边界和异常处理；写完后由引擎校验 Schema。 |
| `FR-S1-04` | 审批 PRD | 引擎 + HITL | 可以批准、直接编辑后继续，或附批注打回。 |
| `FR-S1-05` | 生成 TD | Agent（只读，新开 `S1-TD`） | 深读代码后产出 `td.md`，包含方案、受影响的模块和文件、接口与数据契约、异常处理、测试策略和风险。 |
| `FR-S1-06` | 验证 TD | 引擎 + Agent（只读，新开 `S1-TD-Verify`） | 引擎先做确定性校验：Schema、AC 覆盖、引用的既有路径是否真实存在。再由独立会话对照代码和 PRD，检查 API 幻觉、架构冲突和遗漏，产出 `td-verification.yaml`。不通过时回到 `S1-TD` 修正（上限 2 次）。 |
| `FR-S1-07` | 审批 TD | 引擎 + HITL | 同 `FR-S1-04`。 |
| `FR-S1-08` | 发布规格 | 引擎 | 把产物提交到集成分支，生成 `spec-bundle.yaml`（记录各文件的 SHA-256 和 `ac_source: prd.md`），并冻结规格包。 |

**交付物**：`spec-bundle.yaml`、`repo-context.md`、`decisions.yaml`、`prd.md`、`td.md`、`td-verification.yaml`。

---

### 4.2 Stage 2：代码实现（产出变更包）

**主链路**：`接入规格 → 构建仓库基线 → 设计实施计划和 Task DAG → Plan Gate → 写代码（逐波次） → 实施完整性和 BASIC 检查 → Diff Gate → 发布变更包`

**输入方式（三选一）**：
- 标准模式：直接使用 Stage 1 的 `SpecBundle`；
- `implement` 手写方案：传入一份 Markdown 格式的技术方案或改动说明，引擎会自动封装成临时的 `SpecBundle`（标记 `source: manual`，`ac_source: tasks.yaml`）；
- `--lite`：只传一段需求或 Bug 描述（可以快速澄清 1 轮）。引擎会自动封装（标记 `source: lite`，`ac_source: tasks.yaml`）。

| 编号 | 节点 | 执行者 | 说明 |
| --- | --- | --- | --- |
| `FR-S2-01` | 接入规格 | 引擎 | 校验 `spec-bundle.yaml` 的 Schema 和 SHA-256；手写方案和 `--lite` 模式下自动完成封装。 |
| `FR-S2-02` | 构建仓库基线 | 引擎 | 锁定 `base_commit_sha`，然后**在动代码之前先跑一遍基线构建和测试**，生成 `repo-baseline.yaml`。基线本身已经损坏时直接阻断并转人工处理，避免把旧问题算到这次开发头上。 |
| `FR-S2-03` | 设计实施计划和 Task DAG | Agent（只读，`S2-Plan`） | 产出 `tasks.yaml`。每个 `TASK-*` 都要声明目标、关联的 AC 或 TD 章节、预计修改的文件、`depends_on`（前置依赖）、任务级验收标准和自检命令。**由 AI 根据依赖关系决定哪些任务串行、哪些并行。**`--lite` 和手写方案模式下，还要在 `tasks.yaml` 中给出验收标准（AC）。 |
| `FR-S2-04` | Plan Gate | 引擎（标准模式下可加人工确认） | 确定性校验：Schema；DAG 中不能有环；必选的 AC 都要有任务承接；**同一波次的任务预计修改的文件不能重叠**，一旦重叠就打回，要求改成串行。由引擎按依赖关系计算出波次。不通过时打回 `S2-Plan`（上限 2 次）。**在 `--lite` 和手写方案模式下，Plan Gate 通过时即冻结 `tasks.yaml` 中的 AC**，作为 Stage 3 验收基准。 |
| `FR-S2-05` | 写代码（逐波次） | 引擎 + Agent（读写，`S2-Task[i]`） | 每一波开始时，每个任务从**最新的集成分支 HEAD** 开出 Worktree，并执行依赖引导（见 `FR-KER-05`），然后由外部 Agent 编码。完成后引擎在 Worktree 内跑任务自检，失败时把真实日志回传给 Agent 自愈（上限 2 次）。**单个任务自检通过后即按串行顺序合入集成分支并清理其 Worktree**（遇到冲突时新开 `S2-Merge` 会话处理，上限 1 次，仍失败则转人工）；若同波有任一任务失败，已合入的同波任务成果予以保留，但**下一波不得启动，整次需求也不能准出**；本波全部任务合入后才进入下一波。 |
| `FR-S2-06` | 实施完整性和 BASIC 检查 | 引擎 | 在集成分支上跑全量构建、类型检查、Lint 和测试；同时核对所有任务都已合入，并且没有遗留 `TODO`/`FIXME` 占位或空实现。不通过时新开 `S2-Rework` 修复；如果暴露出设计矛盾，就回退到 Stage 1。 |
| `FR-S2-07` | Diff Gate | 引擎 | 针对 `base_commit_sha..HEAD` 的总改动做检查：① Scope Guard（是否越权修改了受保护路径、锁文件、`spec/*` 或无关模块）；② 密钥扫描；③ 测试防退化（拦截新增的 `skip`/`only`/`xfail` 标记以及测试用例的删除，确有需要时由人工确认放行）。 |
| `FR-S2-08` | 发布变更包 | 引擎 | 冻结 Stage 2 产出的**送验提交（`submitted_commit_sha`）**，生成 `change-bundle.yaml`（记录基线提交、送验提交、每个任务的 Agent、Commit、文件、自检结果和耗时）。 |

**交付物**：`repo-baseline.yaml`、`tasks.yaml`、`change-bundle.yaml`，以及由引擎渲染的 `tasks.md` 和 `diff-summary.md`。

---

### 4.3 Stage 3：质量验证（产出准出包）

**主链路**：`接入与冻结规则 → Code Review → Finding 处置与修复复审 → 生成测试用例 → 自动化测试（单测 / Mock / 轻量集成） → 可选 E2E → 审计与准出`

**输入**：`ChangeBundle`，或任意分支（`verify` 模式）。

| 编号 | 节点 | 执行者 | 说明 |
| --- | --- | --- | --- |
| `FR-S3-01` | 接入与冻结规则 | 引擎 | 接入**送验提交（`submitted_commit_sha`）**，锁定规格版本、门禁阈值和测试命令，生成 `verification-rules.yaml`。 |
| `FR-S3-02` | Code Review | 引擎静态扫描 + Agent（只读，`S3-CR`） | 在独立会话中审查（可以配置成和编码阶段不同的 Agent）。一次调用产出 `findings.yaml`，每条记录包含 `FND-*` 编号、严重度、文件和行号、修复建议以及 `root_cause`。 |
| `FR-S3-03` | Finding 处置与修复复审 | 引擎分流 + Agent（`S3-Fix` / `S3-ReReview`） | **处置规则**：`Blocker`、`Critical`、`Major` 默认必须修复（标准模式下 `Major` 可以由人工豁免并记录；`auto` 模式下不允许静默放行）；`Minor` 只记录。<br>**修复闭环**：新开 `S3-Fix` 在任务 Worktree 里修复 → 轻量 Scope Guard → 合入集成分支 → 新开 `S3-ReReview`，**只复审本轮修复的 Diff** → 未关闭就进入下一轮（上限 2 轮）。<br>**根因分流**：设计缺陷回退到 Stage 1；大范围返工回退到 Stage 2；需求歧义暂停交给人。 |
| `FR-S3-04` | 生成测试用例 | Agent（读写，`S3-TestGen`） | 按照 AC、TD 和 Diff 补齐单测、Mock 场景和轻量集成测试（需要时也编写 E2E 脚本），并贴合项目现有的测试框架。 |
| `FR-S3-05` | 测试改动安检 | 引擎 | `S3-TestGen` 产出代码后做轻量 Scope Guard：**按仓库测试文件匹配规则放行**（默认识别常见布局，包括同目录测试文件如 `*_test.go`、`*.test.*`、`*.spec.*`、`test_*.py` 以及 `tests/**`、`__tests__/**`，支持按仓库配置覆盖），禁止碰生产代码（如允许新增 `service_test.go`，同时拦截修改 `service.go`）和 `spec/*`，同时扫描密钥，并**复用 Stage 2 的测试防退化检查**（发现删除已有用例或新增 `skip`/`only`/`xfail` 时暂停并列出具体改动，由人工确认后再继续）。 |
| `FR-S3-06` | 自动化测试 | 引擎 | 在当前集成分支最新提交上实跑项目测试命令（单测、Mock、轻量集成都在同一个套件里），产出随分支提交的**自包含最小测试证据（`test-report.yaml`）**：至少包含**最终受验提交（`verified_commit_sha`）**、执行命令、退出码、通过率、覆盖率摘要、关键测试用例 / 断言标识，以及脱敏后的关键结果摘要。 |
| `FR-S3-07` | 可选 E2E | 引擎 | 项目配置了 E2E 时才执行，由 E2E 脚本自己负责被测服务的启动和停止；没有配置时标记为 `NotApplicable`。 |
| `FR-S3-08` | 测试失败分诊 | Agent（只读，`S3-Triage`） | 自动化测试或 E2E 失败时，读取失败日志和相关代码，判定根因：**测试代码缺陷**回到 `S3-TestGen` 修正；**生产代码缺陷**进入 `S3-Fix`，修完再走复审和测试重跑；**设计或环境问题**按回退规则处理。分诊修复上限为 2 轮。 |
| `FR-S3-09` | 审计与准出 | Agent（只读，`S3-Audit`）+ 引擎门禁 + HITL | 按 `ac_source` 读取 AC，结合 Finding 结案记录和 `verified_commit_sha` 的实跑证据，逐条判定 `Verified` / `Failed` / `Unverifiable` 并绑定到具体测试用例和断言；**抽查测试真实性与需求匹配度**（不能把被测逻辑本身 Mock 掉，且“测试全绿”不等于“需求已完成”——例如需求是“订单可退款”，若现有测试只测了“能不能下单”，即使全绿也不能标为 `Verified`）。**当测试脚本仅返回退出码和摘要而缺少可核验的用例/断言证据时，明确允许两种结果同时出现（如“测试命令通过；订单退款需求缺少可核验证据”），对应 AC 必须判为 `Unverifiable`；若是必选 AC，引擎门禁直接阻止准出，并提示用户可配置的结构化测试报告方式以补齐证据。** 随后由引擎门禁校验：没有未关闭的必修 Finding、测试 100% 通过、所有必选 AC 都是 `Verified`。标准模式下需要人工终审。 |

**版本绑定与报告有效性规则**：
- **区分送验提交与最终受验提交**：Stage 3 期间的 CR 修复（`S3-Fix`）、补测（`S3-TestGen`）和分诊修复都会在集成分支产生新提交（例如提交 A 送验、提交 B 修复、提交 C 补测试）。最终准出报告（`acceptance-report.yaml` / `delivery-summary.md`）必须明确绑定**最终受验提交（C）**、引用 C 上的实跑测试结果，并能追溯到从 A 到 C 之间历次修复（如 B）的复审记录。
- **报告归档提交不触发循环重验**：仅引擎单纯归档本次生成的报告文件本身（不含 `verification-rules.yaml` 等规则与项目文件）所产生的提交需单独标识，不使当前验证失效；除此之外，代码、测试、依赖、构建配置或验证规则发生变更时，旧报告保留可查，新版本需重新验证。

**报告首页必须说清楚“查了什么”和“结果怎样”（拆成两行，按入口如实填写）**：
- **标准模式（有 PRD / TD）**：
  - `本次检查`：代码审查、自动化测试与需求验收（基于 PRD / TD）
  - `本次结果`：全部门禁及必选 AC 通过时写 **「通过：需求已验收」**（逐条绑定用例与断言）；否则如实列出失败项（如未关闭的必修 Finding、失败用例，或测试命令已通过但因缺少可核验证据被标为 `Unverifiable` 的必选 AC，并提示可配置的测试报告格式）。
- **`--lite` / 手写方案模式（无 PRD / TD）**：
  - `本次检查`：代码审查、自动化测试与任务清单验收（无 PRD / TD，AC 冻结自 `tasks.yaml`）
  - `本次结果`：全部通过时写 **「通过：按任务清单验收」**；否则如实列出失败项（含缺少可核验证据而被标为 `Unverifiable` 的必选 AC 及补配提示）。
- **独立 `verify` 模式（无规格包）**：跳过 AC 逐条验收，只做 CR、补测试和实跑测试（且不自动回退到 Stage 1/2，失败时输出缺陷报告转人工）：
  - `本次检查`：代码审查与自动化测试，**未检查需求覆盖**
  - `本次结果`：通过时写 **「代码已审查，测试已通过。是否满足需求，本次未检查。」**；失败时直白写出失败情况（例如 **「未通过：测试失败（2 个用例失败）」**）。

**交付物**：`verification-rules.yaml`、`findings.yaml`、`test-report.yaml`、`acceptance-report.yaml`，以及由引擎渲染的 `code-review-report.md`、`test-report.md`、`acceptance-report.md`、`delivery-summary.md`。

---

### 4.4 运行模式汇总

| 命令 | 链路 | 场景 |
| --- | --- | --- |
| `run` | Stage 1 → 2 → 3 | 中大型功能开发 |
| `run --lite` | Stage 2（轻量计划）→ Stage 3 | 修 Bug、小改动 |
| `design` | Stage 1 | 只需要产出规格 |
| `implement` | Stage 2（可以串联 Stage 3） | 已有规格包或手写方案 |
| `verify` | Stage 3 | 审查任意分支 |

---

## 5. 统一工程协议

### 5.1 产物契约（`FR-PROTO-01`）

- **ID 前缀**：`REQ-*`、`AC-*`、`TASK-*`、`FND-*`、`TEST-*`、`VER-*`。
- **元数据头**：`artifact_id`、`artifact_type`、`schema_version`、`run_id`、`stage`、`version`、`status`、`producer`、`derived_from`。**单个文件内不写自身的校验码。**
- **校验码集中管理**：各个文件的 SHA-256 统一记录在 `spec-bundle.yaml`、`change-bundle.yaml` 和 `acceptance-report.yaml` 这三份清单里，由引擎负责计算和核对。
- **单一权威文件**：Agent 每类产物只写一份结构化文件；给人看的 `.md` 视图由引擎按模板渲染，不让 AI 写两份。
- **文件契约自愈**：Agent 落盘后由引擎立即校验，不通过就把精确的错误回传给 Agent 修正，最多 2 次。

### 5.2 任务委托与回执（`FR-PROTO-02`）

- **委托包 `TaskDelegation`**：`task_id`、`step`、`mode`（`read_only` / `workspace_write`）、`objective`、`context_files`、`output_dir`、`workspace_path`、`session_policy`（`new` / `resume:<id>`）、`constraints`（预计修改的文件、超时）。
- **回执 `ExecutionReceipt`**：`status`、`session_id`、`produced_files`、`git_changes`、`telemetry`（耗时；如果 CLI 能提供，也包括 Token 和费用）、原始日志路径。
- **A2A 语义对齐**：任务生命周期（提交、执行、需要输入、完成、失败）参照 A2A 的语义设计，方便后续接入远端 Agent。

### 5.3 分级回退与熔断（`FR-PROTO-03`）

| 根因 | 处置 |
| --- | --- |
| `IMPLEMENTATION_DEFECT` | 优先在 Stage 3 内修复；大范围返工时回退到 Stage 2 处理受影响的任务。 |
| `TEST_DEFECT` | 回到 `S3-TestGen` 修正测试代码。 |
| `DESIGN_OR_PLAN_DEFECT` | 回退到 Stage 1（TD）或 Stage 2（计划），然后增量补充任务。 |
| `REQUIREMENT_AMBIGUITY` | 立即暂停，交给人澄清。 |
| `ENVIRONMENT_FAILURE` | 有限次重试；仍失败就保存 Checkpoint 并暂停。 |

**默认上限（开箱即用，可以覆盖）**：

| 项目 | 上限 |
| --- | --- |
| 任务局部自愈 | 2 次 |
| 验证 TD 后修正 | 2 次 |
| Plan Gate 打回 | 2 次 |
| 合并冲突自动解决 | 1 次 |
| CR 修复复审 | 2 轮 |
| 测试分诊修复 | 2 轮 |
| 跨阶段回退 | 共 3 次 |

- 连续两次出现相同的错误签名时，提前熔断。
- 熔断后保存 Checkpoint，进入 `Escalated` 状态，并输出诊断报告（尝试历史、根因演进、建议的介入点）。
- **人工处理后执行 `resume`**：局部计数器清零，跨阶段回退的总计数不清零。
- **费用上限**只对能返回用量的适配器生效；拿不到用量时，靠超时和次数上限兜底。

---

## 6. 工程内核（AgentForge Kernel）需求

| 子系统 | 编号 | 能力 |
| --- | --- | --- |
| 外部 Agent 适配器 | `FR-KER-01` | 统一的 `AgentAdapter` 接口。**V1 只做 Claude Code 和 Codex 两个适配器**，覆盖非交互调用、只读或读写模式（含启动前只读能力预检）、`session_id` 的采集与续聊、工作目录和输出目录绑定、超时强杀、进度提取、用量采集（如果 CLI 能提供）。`doctor` 命令负责预检安装和登录状态。OpenCode 和远端 A2A 后续再接入。 |
| 状态机与 Checkpoint | `FR-KER-02` | 持久化 `WorkflowRun`、`Stage`、`Step`、`Task` 的状态（明确区分 `RUNNING` 与 `COMPLETED`），以追加方式写事件日志；每个节点都会落盘 Checkpoint（包括流式尽早采集的 `session_id`），`resume` 时自动清理未完成任务的残留临时 Worktree，并与 Git 历史对账，满足 3.5 节的幂等恢复与对账异常暂停要求。 |
| 文件契约与门禁 | `FR-KER-03` | Schema 校验、AC 覆盖检查、DAG 环检测和同波次文件重叠检测、Scope Guard、测试防退化、密钥扫描、SHA-256 清单核对、校验失败后的自愈。 |
| 上下文与会话管理 | `FR-KER-04` | 为每次调用组装最小上下文包；执行 3.5 节的会话策略和降级规则。 |
| Git 与执行环境 | `FR-KER-05` | ① 管理集成分支 `af/<run-slug>`、任务 Worktree 和只读临时 Worktree，包括创建、逐波次合并、清理、异常残留回收以及只读步骤后的主目录/受保护引用核对；② **Worktree 依赖引导**：仅对读写任务 Worktree 按配置把本地依赖目录（如 `node_modules`、`.venv`）软链或复制进来，并复制 `.env` 模板，或执行可选的 `worktree_bootstrap` 命令（只读临时 Worktree 不挂载可写依赖软链）；③ 确定性命令运行器负责执行基线检查、构建、Lint、测试和 E2E，采集退出码、耗时和日志。 |
| 阶段安全边界 | `FR-KER-06` | 只读步骤启动前预检限权能力、使用临时 Worktree、屏蔽写类 MCP 并在结束后核对主目录与受保护分支引用；读写步骤只能在分配给它的 Worktree 内操作；`spec/*` 在下游只读；Stage 3 的补测步骤仅允许写入匹配仓库测试文件规则的文件；日志与报告中的密钥自动脱敏。 |

---

## 7. 人机协同、交互与存储规范

### 7.1 HITL 模式（`FR-UX-01`）

| 模式 | 行为 |
| --- | --- |
| `standard`（默认） | 在以下节点暂停：澄清与决策、审批 PRD、审批 TD、Plan Gate（标准模式下默认开启，可以用 `--skip-plan-approval` 跳过）、最终准出。其余节点自动流转。 |
| `auto` | 澄清时自动采用推荐选项，各门禁通过就自动流转；只有在需求歧义、基线损坏或熔断时才暂停。 |

### 7.2 人工修改产物的约定（`FR-UX-02`）

内部项目按照“顺应习惯、不做重型兜底”的原则处理：

| 场景 | 是否允许 | 系统行为 |
| --- | --- | --- |
| **审阅门禁时修改当前产物**（比如正在审批 PRD 时改 `prd.md`，审批 Plan 时改 `tasks.yaml`） | ✅ 允许 | 未批准前中断或连续多次执行 `resume`，用户的草稿修改都必须保留、绝不自动清空；批准离开门禁前，引擎强制重新执行对应完整校验（Schema / 锚点 / 全量 Plan Gate），通过后才冻结并继续。 |
| **异常暂停或熔断时人工救火**（修改代码、解决冲突） | ✅ 允许 | 人工提交（在集成分支或冲突任务 Worktree）后执行 `resume`，引擎将其记为“修复已提交，待复验”，**必须重新执行原来失败的检查或门禁**（通过后才标记完成），绝不因存在人工提交就跳过验证；若仍有未提交的本地修改则暂停提醒，绝不自动清空。 |
| **修改已经冻结、并进入下游的上游产物**（比如已经到了 Stage 3，又去改 `spec/*`） | ⛔ 约定不要这样做 | 交接或 `resume` 时核对 SHA-256 清单，发现被改就报错，提示“请还原该文件，或者显式从对应阶段重新运行”。**不做自动级联重算。** |

### 7.3 CLI、本地控制台与最小配置面（`FR-UX-03`）

| 能力 | 命令 |
| --- | --- |
| 初始化与预检 | `init` / `doctor` |
| 运行 | `run`（支持 `--lite`、`--auto`）/ `design` / `implement` / `verify` |
| 审批、取消与恢复 | `review` / `approve` / `reject` / `cancel` / `resume` |
| 观测与追溯 | `status` / `logs` / `trace` / `cost` |
| 本地网页控制台 | `ui`（启动仅监听 `127.0.0.1` 的本地 Web 控制台，与 CLI 共用执行器） |
| 清理 | `clean`（清理残留的 Worktree 和临时目录） |

**配置项（只保留这几类）**：
1. **Agent**：`default_agent`（`claude-code` / `codex`）；`review_agent`（可选，用于验证、审查、复审、分诊和审计，不填时复用 `default_agent` 的独立会话）。
2. **运行护栏**：HITL 模式、最大并发 Worktree 数（默认 3）、超时、可选的费用上限、5.3 节中各项上限（一般不需要改）。
3. **项目命令**（能自动探测，也可以手动覆盖）：`build`、`lint`、`test`、可选的 `e2e`、受保护路径、测试文件匹配规则（默认兼容常见目录及同目录测试文件）、`worktree_bootstrap`（依赖软链清单或初始化命令）。

### 7.4 双轨存储（`FR-DATA-01`）

1. **交付产物**：提交到集成分支下的 `.agentforge/runs/<run-slug>/`：
   - `spec/`：`spec-bundle.yaml`、`repo-context.md`、`decisions.yaml`、`prd.md`、`td.md`、`td-verification.yaml`
   - `impl/`：`repo-baseline.yaml`、`tasks.yaml`、`tasks.md`*、`change-bundle.yaml`、`diff-summary.md`*
   - `verify/`：`verification-rules.yaml`、`findings.yaml`、`code-review-report.md`*、`test-report.yaml`、`test-report.md`*、`acceptance-report.yaml`、`acceptance-report.md`*、`delivery-summary.md`*

   （带 * 的文件由引擎渲染生成。其中随分支提交的 `test-report.yaml` 和 `acceptance-report.yaml` 必须包含**自包含的最小核验证据**——受验提交 SHA、执行命令、退出码、测试用例/断言标识及脱敏结果摘要，确保接手分支的其他工程师无需访问本机原始日志即可任选一条 `Verified` 的 AC 完成核验。）
2. **运行态数据**：存放在 `.agentforge/state/`（加入 `.gitignore`），包括 SQLite 和脱敏后的 JSONL 事件日志、Checkpoint、调用记录、会话映射、外部 Agent 的原始日志、测试原始输出和临时输出目录。
3. **Worktree 目录**：`.agentforge/worktrees/`（加入 `.gitignore`）。

### 7.5 可追溯性（`FR-DATA-02`）

- **正向**：`AC-*` → TD 章节（标准模式）→ `TASK-*` → Commit（含 `submitted_commit_sha` → 修复提交 → `verified_commit_sha`）→ `FND-*` 复审结案记录与最小测试证据 → `VER-*`。
- **反向**：任意 Commit 或文件 → `TASK-*` → 执行它的 Agent → 设计依据 → 原始需求。

---

## 8. 非功能性需求

| 维度 | 编号 | 要求 |
| --- | --- | --- |
| 安全与隔离 | `NFR-SEC-01` | 不改动用户的原分支和主工作目录；只读步骤做物理隔离；执行 Scope Guard、测试防退化和密钥扫描；产物和日志中不出现明文密钥。 |
| 可恢复性 | `NFR-REL-01` | 任意中断后执行 `resume`，已冻结的产物和已完成的任务不丢失、不重跑。 |
| 防失控 | `NFR-REL-02` | 内置各项重试和回退上限、重复错误检测以及超时保护。 |
| 可替换性 | `NFR-EXT-01` | 新增一个适配器只需要实现 `AgentAdapter` 接口，不需要改动编排逻辑。 |
| 性能 | `NFR-PERF-01` | 引擎自身的调度、校验和 Worktree 创建开销 P95 < 2 秒（不含 Agent 执行和构建耗时）；本地支持 2~4 个任务并行。 |
| 可观测性 | `NFR-OBS-01` | 每个节点的状态、耗时、会话、日志路径、退出码和回退轨迹都以结构化方式落盘。 |
| 兼容性 | `NFR-CMP-01` | V1 支持 macOS 和 Linux；命令自动探测优先覆盖 JS/TS、Python、Go，其他技术栈需要手动配置。 |

---

## 9. 版本规划

> 以下为原始版本演进愿景。当前实际实施顺序以 [近期开发路线图](ROADMAP.md) 为准：本轮优先单机部署阶段 2；Stage 3 质量验证重构与真实业务评测体系均作为下一轮 P0 专项。

### V1（MVP）：本地闭环
- 文件契约 `v0.1`：SpecBundle、TaskDAG、ChangeBundle、Findings、AcceptanceReport 的 Schema，校验与自愈，以及回退和熔断规则。
- Kernel：状态机、Checkpoint、会话管理、集成分支与逐波次合并、只读临时 Worktree、依赖引导、命令运行器和各项门禁。
- 适配器：**Claude Code、Codex**。
- 三个阶段完整实现，加上 `--lite`、`implement` 手写方案入口和 `verify` 降级模式。
- `standard` 和 `auto` 两种 HITL 模式、人工修改约定、双轨存储、CLI 核心命令，以及**单机本地 Web 控制台（`af ui`，仅本机监听、免鉴权、覆盖发起/监控/澄清审批/Diff/报告追溯）**。

### V2：隔离增强与托管集成
- 容器和云端沙箱执行环境。
- GitHub / GitLab 集成：从 Issue 触发、自动提 PR、在 PR 评论中回写准出摘要、响应 Review 评论做定点修复。
- 接入 OpenCode 适配器和远端 A2A Agent。
- 增量迭代（`iterate`）：**是否要做待评估**。

### V3：团队协同服务端与效能看板
- 服务端部署与多人协同：复用 V1 Web 前端，支持多用户并发、跨机器远程执行和后台长耗时任务调度。
- 效能统计：首轮通过率、Finding 分布、回退根因、耗时与用量。

---

## 10. 成功指标与风险

### 10.1 V1 成功指标

| 指标 | 定义 | 目标 |
| --- | --- | --- |
| 端到端准出率 | 选取团队真实的 3~5 个存量仓库需求，在**不人工改代码**的前提下准出可合并分支 | ≥ 70% |
| 适配器可替换性 | Claude Code 和 Codex 互换（包括编码与审查使用不同 Agent 的组合）后都能完成全流程 | 2 种都能跑通 |
| 断点恢复 | 在任意节点（包括任务已合入 Git 但 Checkpoint 尚未写入的崩溃窗口）强制中断后连续执行两次 `resume` | 100% 幂等、不丢失、不重跑已完成部分 |
| 追溯完整度（按入口统计） | 标准模式：必选 AC 追溯到 `PRD/TD → Task → Commit → 实跑最小证据` 的比例；`--lite` / 手写方案：必选 AC 追溯到 `tasks.yaml → Task → Commit → 实跑最小证据` 的比例（无规格独立 `verify` 不计入） | 100% |
| 并行收益 | 存在 3 个以上无依赖任务时，编码子阶段的耗时缩减 | ≥ 30% |

### 10.2 主要风险

| 风险 | 缓解措施 |
| --- | --- |
| 外部 CLI 参数或输出格式变化 | 适配器隔离差异；只读步骤启动前预检限权能力；统一走“落盘 → 校验 → 自愈”；用 `doctor` 预检版本。 |
| 外部 Agent 越权修改代码 | 面向受信任本地仓库与官方 CLI；只读步骤使用无软链临时 Worktree + 事后核对主目录和受保护分支引用；读写步骤限定在各自 Worktree 内并配合 Scope Guard。 |
| 并行任务合并冲突 | Plan Gate 禁止同一波次的任务修改相同文件；按波次合并；冲突先自动解决，失败再转人工。 |
| 自写测试自证通过或误判“测试全绿即需求完成” | 补测步骤仅允许写入匹配测试文件规则的文件；测试由引擎实跑并落盘最小证据；审计逐条核对 AC 与真实断言；无规格 `verify` 直白声明未检查需求。 |
| 频繁调用 CLI 导致耗时和 Token 偏高 | 坚持粗粒度调用；同一目标复用会话；控制上下文体积。 |

---

## 11. 移交 TD 阶段决策清单

1. **实现语言与分发方式**：TS/Node、Go、Rust 或 Python；单个二进制还是通过包管理器分发。
2. **Schema 定义方式**：JSON Schema、Zod 等，以及错误提示规范。
3. **Claude Code / Codex 适配细节**：只读或限权参数及能力预检、输出目录授权方式、`session_id` 的采集与续聊、超时、进度解析和用量采集。
4. **Git 细节**：集成分支和 Worktree 的命名、合并策略（merge 还是 rebase）、报告归档提交标识、冲突处理流程、残留回收，以及只读步骤事后核对机制。
5. **依赖引导与测试匹配策略**：读写 Worktree 各技术栈的软链/复制规则、`worktree_bootstrap` 格式，以及默认测试文件 glob 匹配规则集。
6. **澄清交互**：`questions.yaml` 和 `decisions.yaml` 的结构，以及终端交互形态。
7. **命令自动探测**：JS/TS、Python、Go 的探测规则和覆盖格式。
8. **运行态存储与幂等对账**：SQLite 表结构、JSONL 事件格式，以及 Git 合并与 Checkpoint 崩溃窗口的对账方案。
