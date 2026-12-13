# AgentForge 技术设计文档（TD）

> **当前实现演进说明**：本文档保留 `v1.1.2` 冻结基线（确定性工程内核与单仓运行引擎设计）。当前实现已在此基线上扩展了多仓需求交付中心（`src/agentforge/requirements/`）、复盘与版本化配置治理（`src/agentforge/reviews/`）、Antigravity CLI（`agy`）适配器，以及架构与源码体积静态守卫（`tests/unit/test_architecture_guardrails.py`）；CLI 发起入口已收口为 `af requirement ...` 与 `af ui`。最新分层与工程规范请见 [AGENTS.md](../AGENTS.md)。

| 属性 | 内容 |
| --- | --- |
| **文档编号** | `TD-AF-001` |
| **对应 PRD** | [PRD-AF-001 (`v1.2.4` Frozen)](./PRD.md) |
| **版本** | `v1.1.2` |
| **状态** | 已冻结（Frozen，Ready for Implementation） |
| **核心技术组合** | **Python 3.12+（`asyncio`）+ SQLite + 脱敏 JSONL + 系统 Git + Pydantic/JSON Schema + Claude Code / Codex 内置适配器 + 本地 Web 控制台（FastAPI + React 静态内嵌）** |
| **分发方式** | `uv tool install` / `pipx install`（CLI 命令 `agentforge` / 短别名 `af`；内置前端静态构建产物，终端用户无需安装 Node.js） |

### 修订记录

| 版本 | 主要变更 |
| --- | --- |
| `v1.0.0` | 初版 TD 草案：确定 Python 3.12+、Squash 合并、SQLite + JSONL、Claude Code & Codex 精确 CLI 适配参数与崩溃对账算法。 |
| `v1.1.0` | 确立演进式边界：控制面与本机绝对路径解耦；拆清 `InvocationRecord` 与门禁验收；引入能力矩阵；进程组取消等待；纳入 `questionary`/`junitparser`/`detect-secrets`/`gitleaks`；新增 V1 单机本地 Web 控制台（`af ui`）及适配器双轨测试。 |
| `v1.1.1` | 吸收独立架构评审意见并冻结：长文档（PRD/TD）改纯 Markdown 输出与短结构化数据分治（配套 Strict Schema 净化）；Codex 屏蔽全局 MCP（`-c 'mcp_servers={}'`）与只读续聊降级；`asyncio` 分块拆帧避开 64KB 行上限；`cycle + merge_id` 精确崩溃对账、冲突移至任务 Worktree 解决与人工救火识别；波内任务先完成先合入；跨进程协作取消（`cancel_requested_at`）与 `events.jsonl(seq)` 唯一事件总线；存量测试分层采集；只读核对先查临时 Worktree 本身且主目录支持可解释放行；门禁防假阳性与三入口/报告归档双检闭环。 |
| `v1.1.2` | 吸收实现前文档评审意见并冻结：`RunLock` 改用随进程退出自动释放的 POSIX 系统文件锁（`fcntl.flock`，`FD_CLOEXEC` 防继承，心跳仅作卡顿提示，接管清理残留进程组前校验进程启动时间）；`Reconciler` 按暂停原因分流保护审批草稿、人工未提交修改及任务侧解冲突 Worktree，仅对带 `pending_merge_id` 的未完成合并做定向清理；人工救火提交改为 `PENDING_REVERIFY`（修复已提交，待复验）并强制重跑原失败检查；取消拆分为“已请求取消”与“已确认清理完成”，结合目录占用检查防范脱离 PGID 的残留进程，未确认退出前保留工作目录；补齐 `raw_output` 证据不足时的引擎确定性 `Unverifiable` 判定与补配指引；第 9 节增补对应失败场景验收用例。 |

---

## 1. 技术选型与演进边界

### 1.1 技术栈总览

| 领域 | V1 选型 | 选型理由与 V2/V3 演进路径 |
| --- | --- | --- |
| **执行器运行时** | **Python 3.12+** + `uv` + **`asyncio.create_subprocess_exec`** | 团队最熟、开发快；`create_subprocess_exec` 参数数组传参无 Shell 注入风险，精细掌控进程组、分块流式读取与取消。 |
| **CLI 与交互** | **`typer`** + **`rich`** + **`questionary`** | 强类型命令行、终端状态视图与上下键交互式澄清。 |
| **本地 Web 控制台（`af ui`）** | **`FastAPI`** + **`uvicorn`**（SSE） + **`web/`（React + Vite + TS）** | 前端构建为静态文件内嵌至 `src/agentforge/ui_dist/`，用户本地免装 Node.js；仅监听 `127.0.0.1`。V3 上团队服务端时前端代码与 API 路由 100% 复用。 |
| **契约校验与 Schema** | **`pydantic` v2** + **`pyyaml`** | 短结构化产物经 Strict Schema 净化后喂给外部 CLI 约束输出，同时负责落盘强校验与字段级自愈错误提示。 |
| **存储与事件总线** | 标准库 **`sqlite3`（WAL + `BEGIN IMMEDIATE`，封装 `StateStore` 接口）** + **带 `seq` 的脱敏 `events.jsonl`** | 单机零部署、免驱动编译；`events.jsonl` 兼作 CLI 与 Web 的跨进程事件总线；V3 出现多服务实例写入需求时仅替换 `StateStore` 的 PostgreSQL 实现。 |
| **Git 与路径匹配** | 系统 **`git` CLI** + **`pathspec`** | 避开 `GitPython` 的 worktree 与句柄坑；V2 进容器/云沙箱后仍调用一致的 `git` 命令。`pathspec` 提供与 `.gitignore` 一致的 glob 语义。 |
| **测试证据与安全** | 分层解析（`junitparser` + Go/Jest 原生 JSON 解析 + 原始摘要降级）+ Diff 增量密钥扫描（优先 `gitleaks stdin`，兜底 `detect-secrets`） | 绝不搞挂存量仓库测试命令，也不误扫历史代码债。 |

### 1.2 V1 明确暂不引入（已留好扩展位）

- **暂不引入 LangGraph / Temporal / 远程任务队列**：固定三阶段 + Git Squash 崩溃对账，用 `asyncio` + SQLite + `Reconciler` 100% 透明可控；待 V3 跨机器派单时再评估队列。
- **暂不引入 PostgreSQL**：单机 CLI/本地网页无多实例写入，通过 `StateStore` 接口隔离存储实现。
- **暂不强绑官方 Agent SDK（`claude-agent-sdk` / `openai-codex`）或 ACP**：由内置适配器直接封装 CLI 机器可读输出；未来某家需要会话内交互回调时，仅在对应适配器内部替换，上层公共执行器零改动。

---

## 2. 系统架构与代码目录规划

### 2.1 控制面解耦架构（支持多需求完全并行，CLI 与 Web 互通）

从 V1 起，**所有上层入口（CLI 与本地网页）都只通过统一的控制面接口（`WorkflowController`）与执行器交互**，且控制面请求只传递逻辑标识（`project_id`、`base_commit_sha`、`run_id`、`task_id`），**不传本机绝对路径**。执行器通过 `WorkspaceResolver` 在当前机器上解析项目目录与 Worktree 路径。

- **并发模型**：不同需求（不同 `run_id`）拥有各自独立的集成分支与 Worktree，**天然支持多需求完全并行**；`run_locks` 仅按单个 `run_id` 加锁，纯粹防止同一需求在 CLI 和网页中被重复启动。

```mermaid
flowchart TD
    CLI["CLI 入口 (Typer + Rich + Questionary)"] --> Ctrl
    WebUI["本地 Web 前端 (React + Vite 静态内嵌)"] --> API["FastAPI + SSE (仅 127.0.0.1)"]
    API --> Ctrl

    Ctrl["WorkflowController 统一控制面 (create_run / get_status / request_cancel / clarify / approve / reject / resume)"] --> Lock["RunLock (按 run_id 防重复驱动)"]
    Ctrl --> Engine["WorkflowEngine (三阶段调度 / 回退 / 熔断 / Reconciler)"]

    Engine --> Stages["Stage 1 / Stage 2 / Stage 3 编排器"]
    Stages --> Runner["InvocationRunner 公共执行器 (进程组 / 分块读流 / 协作取消 / 脱敏 / InvocationRecord)"]
    Stages --> Git["GitManager (集成分支 / Worktree / Squash / 事后核对)"]
    Stages --> Gates["GateRunner (PlanGate / ScopeGuard / 防退化 / Diff 密钥扫描 / BASIC)"]
    Stages --> Artifacts["ArtifactManager (契约校验 / SHA-256 清单 / MD 渲染)"]

    Runner --> CC["ClaudeCodeAdapter"]
    Runner --> CX["CodexAdapter"]
    Engine --> Store["StateStore (SQLite WAL)"]
    Engine --> EventLog["脱敏 events.jsonl (单调 seq，跨进程唯一事件总线)"]
    EventLog -.->|"tail + Last-Event-ID"| API
    EventLog -.->|"af logs -f"| CLI
```

### 2.2 代码仓库目录结构

```text
AgentForge/
├── pyproject.toml                  # Python 3.12+ / uv / hatchling 打包配置
├── docs/
│   ├── PRD.md                      # 已冻结 PRD (v1.2.4)
│   └── TD.md                       # 本技术设计文档 (v1.1.2)
├── web/                            # V1 本地 Web 控制台前端源码 (React + Vite + TS)
│   ├── package.json
│   ├── vite.config.ts              # build 输出到 ../src/agentforge/ui_dist/
│   └── src/
│       ├── api/                    # REST + SSE 客户端（强类型对接 FastAPI）
│       ├── pages/                  # Overview / PipelineDAG / ReviewWorkbench / DiffFindings / ReportTrace
│       └── components/
├── src/agentforge/
│   ├── __init__.py
│   ├── ui_dist/                    # 构建时生成的静态资源（打包进 wheel，运行时免 Node）
│   ├── cli/                        # CLI Surface（只调用 WorkflowController）
│   │   ├── app.py                  # init/doctor/run/design/implement/verify/ui/cancel/...
│   │   ├── interactive.py          # questionary 澄清问答与审批交互
│   │   └── views.py                # status/logs/trace/cost 终端展示
│   ├── server/                     # 本地 Web Surface（只调用 WorkflowController）
│   │   ├── app.py                  # FastAPI 应用、127.0.0.1 绑定、Origin+Token 防 CSRF、静态托管
│   │   ├── routes.py               # REST 接口（runs / artifacts / diff / clarify / approve / cancel）
│   │   └── sse.py                  # 基于 events.jsonl(seq) 的跨进程 SSE 推送器
│   ├── control/                    # 统一控制面（无绝对路径协议）
│   │   ├── controller.py           # WorkflowController 核心操作
│   │   ├── models.py               # RunRequest / RunSnapshot / ControlAction 等 DTO
│   │   └── resolver.py             # WorkspaceResolver（逻辑 project_id -> 本机仓库路径映射）
│   ├── config/
│   │   ├── schema.py               # .agentforge/config.yaml Pydantic 模型
│   │   ├── loader.py               # 配置加载与默认值合并
│   │   └── detector.py             # JS/TS、Python、Go 命令与测试规则自动探测
│   ├── contracts/                  # 所有交付产物的 Pydantic v2 模型 (schema_version: "0.1")
│   │   ├── base.py                 # ArtifactHeader、ID 校验、SHA-256、Strict JSON Schema 净化器
│   │   ├── spec.py                 # Questions、Decisions、SpecBundle、TDVerification、Markdown 锚点校验
│   │   ├── impl.py                 # RepoBaseline、TaskDAG、ChangeBundle
│   │   └── verify.py               # VerificationRules、Findings、TestReport、AcceptanceReport
│   ├── adapters/                   # 外部 CLI 适配层与公共进程执行器
│   │   ├── base.py                 # AgentAdapter、CapabilityMatrix、AdapterPlan、ParsedEvent
│   │   ├── runner.py               # 公共执行器：进程组、分块读流、协作取消、脱敏、InvocationRecord
│   │   ├── claude_code.py          # Claude Code CLI 内置适配器
│   │   └── codex.py                # OpenAI Codex CLI 内置适配器
│   ├── kernel/                     # 确定性工程内核
│   │   ├── store.py                # StateStore 抽象接口 + SQLite WAL + 脱敏 events.jsonl(seq)
│   │   ├── lock.py                 # RunLock（按 run_id，POSIX 系统文件锁 fcntl.flock + 心跳卡顿提示 + 进程身份校验）
│   │   ├── reconciler.py           # 崩溃窗口 Git(merge_id) + 产物 <-> SQLite 幂等对账器
│   │   ├── git_manager.py          # 集成分支、Worktree、依赖引导、任务侧解冲突、Squash、事后核对
│   │   ├── command_runner.py       # 构建/Lint/测试/E2E 执行、分层测试报告解析、脱敏采集
│   │   ├── gates.py                # PlanGate、ScopeGuard、测试防退化、Diff 密钥扫描、BASIC
│   │   ├── redactor.py             # 统一密钥脱敏器（日志、事件流、报告共用）
│   │   ├── artifacts.py            # 产物落盘、SHA-256 冻结与校验、两行首页 MD 渲染
│   │   └── error_signature.py      # 错误签名提取与连续重复检测
│   ├── stages/                     # 三阶段编排与 Prompt 模板
│   │   ├── prompts.py
│   │   ├── stage1.py
│   │   ├── stage2.py
│   │   └── stage3.py
│   └── engine/
│       └── workflow.py             # 状态机主循环、波次先完先合、回退路由、熔断与 resume
└── tests/
    ├── fixtures/cli_outputs/       # Claude Code & Codex 脱敏真实回放样本（正常/报错/续聊/未知事件）
    ├── unit/                       # 契约、Strict Schema、DAG、防退化、Diff 密钥、签名、回放单测
    ├── mocks/                      # MockAgentAdapter（支持脚本化输出、延迟与崩溃注入）
    ├── integration/                # 真实临时 Git 仓、崩溃注入、跨进程取消、FastAPI 控制面测试
    └── live/                       # @pytest.mark.live 真实 CLI 必测项（只读保护 + 取消无孤儿进程）
```

---

## 3. 外部 Agent 适配层与公共执行器（`FR-KER-01`）

将“**各家 CLI 差异**”和“**公共进程管控**”彻底分离：
- **每家适配器（`ClaudeCodeAdapter` / `CodexAdapter`）**：负责检测版本与能力矩阵、生成参数数组与 stdin、解析机器可读输出、提取 `session_id` 和结果；
- **公共执行器（`InvocationRunner`）**：统一负责进程组创建、无行长上限并发读流、超时与协作取消、等待整组退出、日志脱敏、写入 `events.jsonl` 以及落盘 `InvocationRecord`。

### 3.1 能力矩阵与按步骤核对

```python
class CapabilityMatrix(BaseModel):
    cli_name: str
    cli_version: str
    installed: bool
    authenticated: bool
    auth_detail: str
    read_only_enforced: bool       # 能否落实原生只读 / 禁写工具 + 屏蔽写类 MCP
    structured_output: bool        # 是否支持 JSON Schema 约束输出
    session_resume: bool           # 是否支持按 session_id 续聊
    stream_progress: bool          # 是否输出实时机器可读进度事件
    cost_telemetry: bool           # 是否返回费用或 Token 用量
```

**按步骤启动前核对规则**：
1. `af doctor` 与本地 Web 首页完整列出每个适配器的 `CapabilityMatrix`；
2. 每次步骤执行前再做轻量核对：
   - **只读步骤**：强要求 `read_only_enforced == True`，不满足直接**暂停阻断**（绝不静默降级为读写模式）；
   - **续聊不可用 / 只读续聊不保契约**：按 PRD §3.5 降级规则自动改为**新开会话 + 注入最新落盘产物与批注/报错摘要**；
   - **无流式进度**：CLI 与网页优雅降级为显示「运行中」+ 已耗时计时；
   - **无费用回传**：费用上限退化为超时与重试上限兜底。

### 3.2 进程组管控、无 64KB 限制分块读流与 `InvocationRecord`

**进程管控规则（`adapters/runner.py`）**：
1. **无 Shell 注入启动与锁句柄隔离**：严格使用 `asyncio.create_subprocess_exec(program, *args, cwd=workdir, stdin=PIPE, stdout=PIPE, stderr=PIPE, start_new_session=True, close_fds=True)`，创建独立进程组（`pgid = proc.pid`）并确保子进程**绝不继承父进程持有的 `RunLock` 文件锁描述符**；同时采集该进程启动时间（`start_time`）与工作目录，登记 `{pgid, pid, start_time, worktree_path}` 到当前 Run 的 `run_locks.active_pgids_json`（供崩溃后接管时校验进程身份，防 PID 复用误杀）。
2. **分块拆帧读流（根治 `asyncio` 64KB 崩溃坑）**：**禁用 `StreamReader.readline()` 默认 64KB 限制**，改用两个异步协程并发调用 `await stream.read(65536)` 并手动按 `\n` 拆帧，避免单条数百 KB~数 MB 的流式 JSON 触发 `LimitOverrunError`。每拆出完整一行立即经 `Redactor` 脱敏落盘并交给适配器 `parse_line()` 尽早提取 `session_id` 与进度事件。
3. **协作取消与两阶段确认清理（拆分“已请求取消”与“已确认清理完成”）**：
   - 运行期间每 `0.5s` 检查当前 Run 的 `cancel_requested_at` 标志或是否到达 `timeout_sec`；
   - 触发取消或超时后，先停止后续调度（Run 进入 `CANCELING` / 步骤停止派发），再执行退出确认：
     1. 先发 `os.killpg(pgid, signal.SIGTERM)` 请求优雅退出，等待最多 5 秒；
     2. 未退出则发 `os.killpg(pgid, signal.SIGKILL)` 强杀整组并 `await proc.wait()`；
     3. 轮询 `os.killpg(pgid, 0)` 直到收到 `ESRCH`（每 100ms 检查一次，硬超时 3 秒），**同时核查目标任务 Worktree 是否仍有存活进程占用**（防范测试脚本通过 `setsid` 等方式脱离 PGID 后继续向目录写文件：Linux 扫描 `/proc/<pid>/{cwd,fd}` 或启用 `PR_SET_CHILD_SUBREAPER` 追踪子孙进程，macOS 通过 `lsof` 核查该目录打开句柄与工作目录）；
     4. **仅当进程组已确认退出且目标 Worktree 无任何存活进程占用时**，才从 `active_pgids_json` 注销该记录、**安全回收/清理该任务 Worktree**，并将 Run 标记为 `CANCELED`（已确认清理完成）；
     5. **若超时后仍无法确认子进程全部退出或检测到目录仍被进程占用**：**严禁删除该 Worktree**，保留目录与 `active_pgids_json` 记录，将 Run 置为 `CANCEL_PENDING_CLEANUP`，向 CLI 与 Web 明确展示「任务已停止调度，进程清理待确认」以及残留 PID 与目录路径；待残留进程退出后，经再次 `af cancel` / `af clean` 复检确认无占用，再回收 Worktree 并转为 `CANCELED`。
4. **独立调用记录（`InvocationRecord`）——彻底拆开“调用结果”与“业务验收”**：

```python
class ExitReason(str, Enum):
    SUCCEEDED = "succeeded"    # CLI 进程退出码为 0
    FAILED = "failed"          # CLI 进程非零退出或启动/认证失败
    TIMEOUT = "timeout"        # 超时被执行器终止
    CANCELED = "canceled"      # 被用户主动取消

class InvocationRecord(BaseModel):
    invocation_id: str                  # 唯一调用编号，如 inv_01J...
    run_id: str
    cycle: int                          # 跨阶段回退轮次，默认 1
    step_key: str                       # 如 S2-Task:TASK-002
    task_id: str | None
    cli_name: str                       # claude-code | codex
    cli_version: str
    mode: Literal["read_only", "workspace_write"]
    workspace_commit_sha: str           # 启动时工作目录所对应的 Git 提交
    session_id: str | None
    session_resumed: bool
    exit_reason: ExitReason
    exit_code: int | None
    artifact_paths: list[str]
    duration_ms: int
    usage: UsageTelemetry | None
    raw_log_path: str                   # 相对 .agentforge/state/ 的脱敏日志路径
    error_summary: str | None = None
```

### 3.3 短结构化数据 vs 长文档的输出通道分治（避免超长 Markdown 塞进 JSON 截断）

为彻底避免几百行带代码块/Mermaid 的文档塞进 JSON 字符串导致转义失败或截断：
- **短结构化产物走 JSON Schema 通道**：`questions`、`td-verification`、`tasks`、`findings`、`triage`、`audit` 等字段清晰的产物，通过 `to_strict_json_schema(model)`（统一补齐 `additionalProperties: false`、规范 `required` 并内联不兼容的 `$defs`/默认值，同时兼容 Claude Code 与 OpenAI Strict Structured Output）约束输出；
- **长文档产物走纯 Markdown 通道**：`repo-context.md`、`prd.md`、`td.md` 直接要求只读 Agent 在最终回复中输出规范 Markdown（`FR-S1-01` 拆为一次调用内固定分隔符输出 `repo-context.md` 与末尾 YAML/JSON 块 `questions`，或由引擎确定性分段提取），由引擎校验必需章节与 `REQ-*`/`AC-*` 锚点后落盘。

### 3.4 Claude Code 内置适配器（`claude`）

| 能力 | 具体实现 |
| --- | --- |
| **版本与登录检测** | `claude --version`；`claude auth status`（退出码 `0` 且解析 JSON `authMethod`，同时兼容 `ANTHROPIC_API_KEY`）。 |
| **只读能力核验** | 检查 CLI 参数支持并通过 `tests/live/` 实测确认只读模式能真正禁写并交付结果。 |
| **只读模式启动** | `["claude", "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk", "--allowedTools", "Read,Glob,Grep", "--disallowedTools", "Edit,Write,NotebookEdit,Bash,mcp__*"]`；短结构化步骤追加 `["--json-schema", strict_schema_json]`（注意在 M2 live 实测核实 `--allowedTools` 不拦截 `--json-schema` 内部 `StructuredOutput` 工具；如 CLI 版本要求显式放行则追加 `StructuredOutput`）。Prompt 经 `stdin` 传入；不传 `--bare`（兼容订阅 OAuth）与 `--strict-mcp-config`（兼容企业 `managed-mcp.json`）。 |
| **读写模式启动** | `["claude", "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk", "--allowedTools", "Read,Glob,Grep,Edit,Write,NotebookEdit,Bash", "--disallowedTools", "mcp__*"]`（有费用上限时追加 `--max-budget-usd`）。 |
| **流式解析与前向兼容** | 首条 `system/init` 立即回调落盘 `session_id`；最后一条 `type == "result"` 提取 `structured_output`（短结构化）或 `result`（长 Markdown）与 `total_cost_usd`；**遇到未知事件类型静默忽略，绝不抛异常**。 |
| **续聊与费用核算** | 续聊追加 `["--resume", session_id]`。M2 离线回放“③ 续聊样本”实测验证当前版本 `total_cost_usd` 为会话累计值还是当次增量后再锁定差值逻辑，防重复计费或误归零。 |

### 3.5 OpenAI Codex 内置适配器（`codex`）

| 能力 | 具体实现 |
| --- | --- |
| **版本与登录检测** | `codex --version`；优先检测 `CODEX_API_KEY` / `OPENAI_API_KEY`，否则运行 `codex login status`（退出码 `0` 视为已认证；自定义 provider 误报时给出警告不阻断）。 |
| **只读模式启动** | `["codex", "-a", "never", "-c", "mcp_servers={}", "exec", "-C", workdir, "--sandbox", "read-only", "--json", "-o", out_path, "-"]`；短结构化步骤追加 `["--output-schema", strict_schema_file]`。**显式传 `-c 'mcp_servers={}'` 屏蔽 `~/.codex/config.toml` 全局写类 MCP**，且**不传 `--trust`** 屏蔽项目级 MCP；严禁使用已废弃的 `--full-auto`。 |
| **读写模式启动** | `["codex", "-a", "never", "exec", "-C", workdir, "--sandbox", "workspace-write", "--json", "-"]`。 |
| **只读续聊降级策略** | 因 `codex exec resume` 不支持 `-o` 与 `--output-schema`，对于需要强结构化输出的只读修订/自愈步骤，Codex 适配器直接触发 PRD §3.5 降级规则：**新开只读会话 + 注入最新落盘产物与批注/报错摘要**，保证沙箱与 Schema 契约零妥协；长 Markdown 修订与读写任务可正常使用 `codex -a never exec -C <workdir> --sandbox <mode> --json resume <thread_id> -`。 |
| **流式解析与前向兼容** | 首条 `type == "thread.started"` 立即提取 `thread_id` 作 `session_id` 落盘；累加 `turn.completed.usage`；优先读取 `-o` 文件，缺失时回退最后一条 `agent_message`；**未知事件类型优雅忽略**。 |

---

## 4. 数据契约与 Schema 体系（`FR-PROTO-01`）

### 4.1 公共元数据头与单一权威原则

所有结构化 YAML 交付产物共用 `ArtifactHeader`（**单文件内不写 `content_hash`**，SHA-256 集中记录在 `spec-bundle.yaml`、`change-bundle.yaml`、`acceptance-report.yaml` 清单中）：

```python
class ArtifactHeader(BaseModel):
    artifact_id: str          # REQ-001 / AC-001 / TASK-001 / FND-001 / TEST-001 / VER-001
    artifact_type: str
    schema_version: Literal["0.1"] = "0.1"
    run_id: str
    stage: Literal["stage1", "stage2", "stage3"]
    version: int = 1
    status: Literal["draft", "frozen", "superseded"] = "draft"
    producer: str             # 如 "agent:claude-code:S1-PRD" 或 "engine:kernel"
    derived_from: list[str] = Field(default_factory=list)
```

- **单一权威 + 引擎渲染**：AI 只产出权威结构化数据或权威长文档；给人看的 `tasks.md`、`diff-summary.md`、`code-review-report.md`、`test-report.md`、`acceptance-report.md`、`delivery-summary.md` 全部由引擎按模板渲染。
- **契约自愈**：校验失败时压缩 `ValidationError.errors()` 或缺失的 Markdown 锚点清单回传自愈（上限 2 次）。

### 4.2 核心产物与三入口封装规格

| 阶段 / 入口 | 权威文件 | 核心字段与强校验要点 |
| --- | --- | --- |
| **Stage 1（标准）** | `questions.yaml` / `decisions.yaml` / `prd.md` / `td.md` / `td-verification.yaml` / `spec-bundle.yaml` | `prd.md` 必含 `REQ-*`、`AC-*`（标明必选/可选）；`spec-bundle.yaml` 冻结 `source: stage1`、`ac_source: prd.md`、`required_acs[]` 及 `files[].sha256`。 |
| **`--lite` 入口** | `spec/spec-bundle.yaml` + 可选 `spec/decisions.yaml` | 复用统一 `Clarify` 节点做可选 1 轮快速澄清落盘 `decisions.yaml`；自动封装 `spec-bundle.yaml`（`source: lite`，`ac_source: tasks.yaml`），进入 Stage 2 后在 Plan Gate 通过时冻结 `tasks.yaml` 中的 AC。 |
| **`implement` 手写方案** | `spec/manual-spec.md` + `spec/spec-bundle.yaml` | CLI/Web 经控制面传入方案正文（不传本机路径），引擎落盘冻结为 `spec/manual-spec.md` 并封装 `spec-bundle.yaml`（`source: manual`，`ac_source: tasks.yaml`）。 |
| **`verify` 独立入口** | 仅 `verify/*`（无 `spec/*`） | 支持 `--base <ref>`（默认计算与主分支的 `merge-base`）作 `base_commit_sha`，以目标分支 HEAD 作 `submitted_commit_sha`，从其切出集成分支 `af/<run-slug>`（不碰原分支），确保 CR Diff 有效。 |
| **Stage 2** | `repo-baseline.yaml` / `tasks.yaml` / `change-bundle.yaml` | `tasks.yaml` 含 `expected_files`、`depends_on`、`wave`（引擎回填），跨阶段回退增量规划时新 `TASK-*` ID 全局单调递增；`change-bundle.yaml` 冻结 `base_commit_sha` 与**送验提交 `submitted_commit_sha`**。 |
| **Stage 3** | `verification-rules.yaml` / `findings.yaml` / `test-report.yaml` / `acceptance-report.yaml` | `test-report.yaml` 随分支提交**自包含最小证据**（`verified_commit_sha`、`command`、`exit_code`、`parse_mode`、`summary`、`cases[]`、脱敏摘要 `redacted_excerpt` 上限 4 KB）；`acceptance-report.yaml` 绑定 `submitted_commit_sha` → `fix_trail[]` → `verified_commit_sha` 及首页两行结论标签。 |

---

## 5. Git 编排、Squash 合并与只读核对（`FR-KER-05` / `FR-KER-06`）

### 5.1 分支、Worktree、草稿落盘与先完先合流程

- **分支与目录**：
  - `run-slug`：`<YYYYMMDD>-<short-slug>-<4位hex>`
  - 集成分支：`af/<run-slug>`（检出至 `.agentforge/worktrees/<run-slug>/integration`，绝不动主工作目录与用户原分支）
  - **审批草稿统一落盘位置**：所有待审批草稿（`prd.md`、`td.md`、`tasks.yaml` 等）统一写入 `integration` Worktree 的 `.agentforge/runs/<run-slug>/` 目标路径（暂未冻结提交，用户可在编辑器或 `af ui` 直接微调，批准并重检通过后再冻结提交）；等待审批期间（`PAUSED_HITL`）受 `Reconciler` 保护，中断或重复 `resume` **绝不**触发自动 `reset`/`clean`。
  - 读写任务 Worktree：`.agentforge/worktrees/<run-slug>/task-<TASK-ID>`（临时分支 `af-tmp/<run-slug>/<TASK-ID>`）
  - 只读临时 Worktree：`.agentforge/worktrees/<run-slug>/ro-<step>-<seq>`（`git worktree add --detach`，**严禁挂载可写依赖软链**）
- **波内“先完先合” + 任务侧解冲突（避免脏 `integration` 与成果浪费）**：
  1. 同波次任务并行在各自 Worktree 编码与自检（Plan Gate 已确保同波预计修改文件无重叠）；
  2. **单个任务自检通过后立即申请本需求的 `integration` 合并协程锁**，尝试 `git merge --squash af-tmp/...`；
     - **无冲突**：直接提交 1 个干净的 Squash commit（带 `AgentForge-Merge-Id` 等 Trailer），更新 SQLite `COMPLETED` 并清理其 Worktree——即使同波其他任务随后失败，已成功任务也已安全落袋、绝不重跑；但**只要同波有任一任务失败，下一波不得启动，整次需求也不能准出**；
     - **发生冲突**：**立即仅撤销本次合并对 `integration` 的变更（`git reset --hard HEAD` 并清理本次合并引入的未跟踪冲突文件及 `.git/SQUASH_MSG`，且前提是进入合并前 `integration` 本身干净无待审批草稿）**；切回该**任务 Worktree** 内执行 `git merge <integration_head>`，新开 `S2-Merge[m]` 在任务 Worktree 中解决冲突并重跑任务自检（上限 1 次，仍失败转人工并记录 `pause_reason = 'ESCALATED_CONFLICT'`，**保留该任务 Worktree 供人工解决，恢复时不得误删**），通过后再往干净的 `integration` 执行无冲突 Squash 提交！
  3. 当前波次所有任务全部 `COMPLETED` 后，下一波从最新 `integration` HEAD 开出。
- **Git Trailer 规范（带唯一 `merge_id`）**：

  ```text
  feat(af): implement TASK-002 refund service

  AgentForge-Run: run_01J...
  AgentForge-Cycle: 1
  AgentForge-Merge-Id: mrg_01J...
  AgentForge-Commit-Kind: task-squash
  AgentForge-Stage: stage2
  AgentForge-Step: S2-Task:TASK-002
  AgentForge-Task: TASK-002
  AgentForge-Invocation: inv_01J...
  AgentForge-Agent: claude-code
  ```

  `AgentForge-Commit-Kind` 枚举：`spec-freeze`、`plan-freeze`、`task-squash`、`rework-squash`、`change-freeze`、`rules-freeze`、`fix-squash`、`testgen-squash`、`report-archive`。

  > **注**：`S3-TestGen` 在测试分诊打回重新补测时，因上一轮临时 Worktree 已清理，直接新开会话并注入测试 Diff 与失败日志，避免续聊因旧 cwd 消失而降级报错。

### 5.2 读写依赖引导与只读步骤双层事后核对

- **读写依赖引导（仅限读写 Worktree）**：JS/TS 默认软链 `node_modules`；Python 默认软链 `.venv`（支持配置 `copy`）；Go 共享 `GOMODCACHE`；支持 `.env` 复制与可选 `worktree_bootstrap`。清理 Worktree 前仅 `unlink` 软链本身。
- **只读步骤双层事后核对（落地 PRD §3.4，零漏报且不误伤用户在主目录工作）**：
  1. **第一层（强阻断，零误报）**：进程组确认退出后、**删除只读临时 Worktree 之前**，先校验：① 该临时 Worktree 自身的 `git status --porcelain=v1 -uall` 为空且 `HEAD` 未变；② 集成分支 `integration_head_sha` 未变。任意一项异常立刻强阻断置 `Escalated`（`READONLY_VIOLATION_DETECTED`）。随后删除临时 Worktree。
  2. **第二层（主工作目录与原分支可解释核对）**：步骤前后分别采集主目录 `git status --porcelain=v1 -uall`、已有 dirty 文件的 `(size, mtime_ns)` 摘要，以及用户原分支 `orig_branch_ref`。若检测到变化，暂停并**明确列出变动文件清单**——如果只是用户本人在跑 AgentForge 期间顺手改了主目录代码，允许用户一键确认「系本人修改」后继续恢复，避免高频误杀。

---

## 6. 存储、协作取消与崩溃窗口幂等对账（`FR-KER-02`）

### 6.1 SQLite 表结构与并发事务规范

所有连接强制执行 `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;`，所有写操作均使用短事务 + `BEGIN IMMEDIATE`：

```sql
CREATE TABLE projects (
    project_id          TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    local_root_path     TEXT NOT NULL,     -- 仅执行器内部解析使用，不暴露进控制面
    created_at          TEXT NOT NULL
);

CREATE TABLE runs (
    run_id                TEXT PRIMARY KEY,
    project_id            TEXT NOT NULL,
    run_slug              TEXT UNIQUE NOT NULL,
    entry_mode            TEXT NOT NULL,   -- standard | lite | manual | design | verify
    hitl_mode             TEXT NOT NULL,   -- standard | auto
    status                TEXT NOT NULL,   -- INIT | RUNNING | PAUSED_HITL | ESCALATED | CANCELING | CANCEL_PENDING_CLEANUP | CANCELED | COMPLETED | FAILED
    pause_reason          TEXT,            -- HITL_APPROVAL | ESCALATED_CHECK_FAILED | ESCALATED_CONFLICT | ESCALATED_OTHER
    pause_context_json    TEXT,            -- 暂停上下文（如待审批草稿路径、冲突任务 task_id/worktree_path、原失败检查标识）
    current_cycle         INTEGER NOT NULL DEFAULT 1, -- 跨阶段回退递增
    current_stage         TEXT NOT NULL,
    current_step          TEXT NOT NULL,
    orig_branch           TEXT NOT NULL,
    base_commit_sha       TEXT NOT NULL,
    integration_branch    TEXT NOT NULL,
    submitted_commit_sha  TEXT,
    verified_commit_sha   TEXT,
    paused_head_sha       TEXT,            -- ESCALATED 暂停时的集成分支 HEAD，用于识别人工救火提交
    cross_stage_rollbacks INTEGER NOT NULL DEFAULT 0, -- 人工恢复后不清零
    cancel_requested_at   TEXT,            -- 跨进程协作取消标志，绝不抢锁
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL
);

CREATE TABLE step_states (
    run_id              TEXT NOT NULL,
    cycle               INTEGER NOT NULL DEFAULT 1,
    step_key            TEXT NOT NULL,     -- S1-PRD / S2-Task:TASK-002 / S3-Fix:r1
    stage               TEXT NOT NULL,
    status              TEXT NOT NULL,     -- PENDING | RUNNING | MERGING | PENDING_REVERIFY | COMPLETED | FAILED | CANCELED
    attempt             INTEGER NOT NULL DEFAULT 0,
    session_id          TEXT,
    pending_merge_id    TEXT,              -- 合入前写入的唯一 merge_id，供精确对账与定向清理
    commit_sha          TEXT,
    last_error_sig      TEXT,
    same_error_count    INTEGER NOT NULL DEFAULT 0,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (run_id, cycle, step_key)
);

CREATE TABLE invocations (
    invocation_id        TEXT PRIMARY KEY,
    run_id               TEXT NOT NULL,
    cycle                INTEGER NOT NULL,
    step_key             TEXT NOT NULL,
    task_id              TEXT,
    cli_name             TEXT NOT NULL,
    cli_version          TEXT NOT NULL,
    mode                 TEXT NOT NULL,
    workspace_commit_sha TEXT NOT NULL,
    session_id           TEXT,
    session_resumed      INTEGER NOT NULL DEFAULT 0,
    exit_reason          TEXT NOT NULL,    -- succeeded | failed | timeout | canceled
    exit_code            INTEGER,
    artifact_paths_json  TEXT NOT NULL,
    duration_ms          INTEGER NOT NULL,
    input_tokens         INTEGER,
    output_tokens        INTEGER,
    cost_usd             REAL,
    raw_log_path         TEXT NOT NULL,
    error_summary        TEXT,
    created_at           TEXT NOT NULL
);

CREATE TABLE run_locks (
    run_id              TEXT PRIMARY KEY,  -- 仅作观测与残留登记；真实执行权由系统文件锁 run.lock 仲裁
    owner_pid           INTEGER NOT NULL,
    owner_start_time    TEXT NOT NULL,     -- 持锁进程启动时间，防 PID 复用误判
    surface             TEXT NOT NULL,     -- cli | web
    active_pgids_json   TEXT NOT NULL DEFAULT '[]', -- [{pgid, pid, start_time, worktree_path}]
    acquired_at         TEXT NOT NULL,
    heartbeat_at        TEXT NOT NULL      -- 仅作“可能卡住”的观测提示，绝不作为接管依据
);
```

### 6.2 执行权文件锁、跨进程协作取消与唯一事件总线

1. **执行权唯一性（POSIX 系统文件锁 + 心跳仅作卡顿提示）**：
   - V1 仅在本机 POSIX 环境（Linux / macOS）运行。获取单个 `run_id` 的执行权**以 `.agentforge/state/runs/<run_slug>/run.lock` 上的系统文件锁为唯一仲裁依据**：调用 `fcntl.flock(fd, LOCK_EX | LOCK_NB)` 获取非阻塞独占锁，并确保锁文件描述符启用 `FD_CLOEXEC` 且启动子进程时严格 `close_fds=True`（**防止子进程继承锁句柄**）；
   - **绝不因心跳超时强行接管**：只要原执行器进程仍存活（即使遭遇 `SIGSTOP`、调试器挂起、系统休眠或同步 IO 卡顿超过 15 秒），内核不会释放该文件锁；此时任何新执行器（CLI 或 Web 点击 `resume`）尝试抢锁必定立即失败，确保任意时刻至多一个执行器有权写入该 Run；
   - `run_locks.heartbeat_at`（每 5s 刷新）**仅用于观测提示**：当发现锁仍被占用且 `heartbeat_at` 超过 15 秒未更新时，CLI 与 Web 仅提示「原执行器可能卡住（PID xxx）」，不得接管；
   - **进程退出后的自动释放与安全兜底清理**：一旦原执行器正常退出或崩溃被杀，操作系统自动释放 `run.lock`。新执行器拿到 `run.lock` 后，若发现 `run_locks.active_pgids_json` 中存在未注销记录（子进程因 `start_new_session=True` 在父进程死后仍可能存活），必须**先核对进程身份（比对目标 PID 对应的系统进程启动时间 `start_time`，防止 PID 复用误杀无关进程）**，仅对确认属于旧 Run 的残留进程组执行 §3.2 的终止与目录占用确认流程，确认无占用后再回收对应 Worktree 并进入 `Reconciler`。
2. **协作取消（杜绝 CLI ↔ Web 抢锁死锁，拆分“已请求取消”与“已确认清理完成”）**：
   - `WorkflowController.request_cancel(run_id)` **不抢 `run.lock`**，直接向 `runs.cancel_requested_at` 写入时间戳；
   - 若原执行器存活（持锁中），每 `0.5s` 检查该位，命中后由本进程按 §3.2 两阶段流程停止后续调度（`CANCELING`）、终止 `active_pgids`、核查目录无残留进程占用后回收 Worktree、将 Run 置为 `CANCELED` 并释放文件锁（绝不误杀 `af ui` 服务进程）；若超时仍无法确认子进程全部退出，则保留 Worktree 并置为 `CANCEL_PENDING_CLEANUP`（「任务已停止调度，进程清理待确认」）；
   - 若原执行器已死（非阻塞获取 `run.lock` 成功），则由当前进程按上述安全兜底流程核对进程身份、终止残留子进程并做目录占用确认，确认无占用后再回收 Worktree 置为 `CANCELED`（未确认退出则同样保留目录停在 `CANCEL_PENDING_CLEANUP`）。
3. **跨进程唯一事件总线（脱敏 `events.jsonl`）**：
   - 每个 Run 的 `.agentforge/state/runs/<run_slug>/events.jsonl` 每行包含单调递增 `seq`（通过 SQLite 或原子追加维护）、`ts`、`run_id`、`event_type`、`step_key`、`payload`（统一经 `Redactor` 脱敏）；
   - Web SSE 接口与 `af logs -f` 统一 tail 该文件并支持 `Last-Event-ID = seq` 断线补推——无论 Run 是从 CLI 还是从网页发起，两边实时进度与日志 100% 互通。

### 6.3 按暂停原因分流的崩溃窗口与人工救火幂等对账算法（满足 PRD P0-2 & §7.2）

写入代码合并前，引擎严格按三步执行：**SQLite 事务写入 `status = 'MERGING', pending_merge_id = <mrg_id>` → 执行带 `AgentForge-Merge-Id: <mrg_id>` Trailer 的 Squash 提交 → SQLite 事务更新 `status = 'COMPLETED', commit_sha = <sha>, pending_merge_id = NULL`**。

`resume` 启动并获取 `run.lock` 后，`Reconciler.reconcile(run)` 按以下顺序执行（**核心铁律：先按暂停原因分流，严禁对 `integration` 或人工修复目录做无差别 `git reset --hard && git clean -fd`**）：
1. **核对上游已冻结清单**：校验 `spec/*` 等已冻结上游文件的 SHA-256，发现被改直接报错阻断，提示还原或从对应阶段显式重跑；
2. **先按暂停原因恢复，保护审批草稿与人工修复**：
   - **等待审批暂停（`run.status == 'PAUSED_HITL'` / `pause_reason == 'HITL_APPROVAL'`）**：直接保留并重新加载 `integration` Worktree 中的待审批草稿（如用户修改后的 `prd.md`、`td.md`、`tasks.yaml`），**严禁执行 `git reset --hard` 或 `git clean -fd`**；无论中途关闭并连续执行多少次 `resume`，用户修改都保持无损，批准离开门禁前仍强制重跑对应全套校验（Schema / 锚点 / 全量 Plan Gate）；
   - **异常暂停与人工救火（`run.status == 'ESCALATED'`，PRD §7.2）**：
     - **保护未提交的人工改动**：若 `integration` 或被标记为 `ESCALATED_CONFLICT` 的任务 Worktree 中存在人工未提交的改动，**严禁自动清理或删除目录**，暂停并明确提示用户先提交修复或手动还原后再 `resume`；
     - **任务侧冲突修复（`pause_reason == 'ESCALATED_CONFLICT'`）**：若检测到对应任务 Worktree 中用户已提交冲突解决结果且工作树干净，将该步骤标为 `PENDING_REVERIFY`（修复已提交，待复验）、清零局部计数器（`attempt`/`same_error_count`；`cross_stage_rollbacks` 不清零），**先在该任务 Worktree 上重跑原失败的任务自检，通过后再执行 Squash 合并到 `integration`**；
     - **集成分支人工提交修复**：若集成分支当前 HEAD 相对 `paused_head_sha` 存在人工新增提交（无 `AgentForge-*` Trailer），向用户展示该提交并确认后，**严禁直接将原暂停步骤标为 `COMPLETED`**，而是将其标为 **`PENDING_REVERIFY`（修复已提交，待复验）**、清零本轮局部重试计数器（`attempt`/`same_error_count`；`cross_stage_rollbacks` 保持不清零），随后**在集成分支最新 HEAD 上重新执行原来失败的检查或门禁**（如任务自检、BASIC、Diff Gate、自动化测试或 CR 复审；若原暂停步骤为 Agent 编码/修复步骤，则复验其对应的确定性检查而非重跑 Agent）——**只有复验通过后才将该步骤标为 `COMPLETED`**；若人工改动并未修好问题，应再次报告同一失败并阻断继续；
3. **仅针对“可确认属于未完成合并的残留”执行定向清理 + 校验已完成历史**：
   - 仅当存在 `step_states.status == 'MERGING'` 且 `pending_merge_id IS NOT NULL`（能明确归因于上一次未完成 Squash 合并）且该 `merge_id` 尚未提交到集成分支时，才清理与该次未完成合并直接相关的暂存区/合并标记（移除 `.git/SQUASH_MSG` / `MERGE_HEAD`、还原暂存区及仅属于本次合并引入的冲突路径），**绝不对其他暂停场景或整个 `integration` 目录无差别执行 `git clean -fd`**；
   - 同步确认 SQLite 中所有 `COMPLETED` 步骤的 `commit_sha` 均在当前集成分支历史中，若缺失或历史被手工 `reset` 改写则暂停进 `ESCALATED` 请人工确认；
4. **精确恢复崩溃窗口中的 `MERGING` / `RUNNING` 步骤**：
   - 对 `MERGING` 步骤仅按 **`run_id + pending_merge_id`** 检索集成分支 Trailer（杜绝多次返工/回退撞车）：
     - **已找到对应 `merge_id` 提交**（说明在合并后、落盘 SQLite 前崩溃）：幂等补齐 SQLite 为 `COMPLETED` + 写入 `commit_sha`、清除 `pending_merge_id`、确认无残留进程占用后清理残留临时 Worktree，**不重跑 Agent、不重复合并**；
     - **未找到**：按步骤 3 完成该次未完成合并的定向清理后，若任务 Worktree 完整且已通过自检则重试 Squash 合并，否则确认无残留进程占用后删除半截 Worktree，从集成分支最新 HEAD 重开干净 Worktree 并新开会话重跑该单个 Task（已合入的其他 Task 绝不重跑）；
   - 对非人工接管的 `RUNNING` 步骤：只读步骤校验已落盘产物或降级新开重跑；写代码步骤在确认无残留进程占用后删除未合并半截 Worktree，从集成分支最新 HEAD 重开干净 Worktree 并新开会话重跑该单个 Task（同波已合入的其他 Task 绝不重跑）。

---

## 7. 确定性门禁、分层测试采集与报告有效性（`FR-KER-03`）

### 7.1 门禁清单（防假阳性增强）

| 门禁 | 触发点 | 确定性实现 |
| --- | --- | --- |
| **Plan Gate（含微调重检）** | `FR-S2-04` 及审批离开前 | Pydantic Schema 校验 + Kahn 拓扑排序判环并重算 `wave` + 必选 AC 100% 承接 + 同波次 `expected_files` 交集检测；`--lite`/`manual` 通过即冻结 AC。**审批暂停时人工修改 `tasks.yaml` 后，离开门禁前强制重跑全套 Plan Gate！** |
| **Scope Guard** | `FR-S2-07`、`FR-S3-03` | 禁止下游改动 `spec/*` 与 `protected_paths`。 |
| **测试改动安检** | `FR-S3-05` | `pathspec` 按仓库 `test_file_patterns` 放行（默认：`*_test.go`、`*.test.*`、`*.spec.*`、`test_*.py`、`*_test.py`、`tests/**`、`test/**`、`__tests__/**`、`e2e/**`），允许同目录新建 `service_test.go` 同时拦截改 `service.go`；叠加 Diff 密钥扫描与测试防退化检查。 |
| **测试防退化（Stage 2 & 3 复用）** | `FR-S2-07`、`FR-S3-05` | **仅扫描匹配 `test_file_patterns` 的变更文件**（用 `git diff -M -U0` 识别重命名，绝不误伤业务代码里的 `query.skip()`）：拦截测试框架跳过/独占语法（`(it|test|describe|context)\.(skip|only)\(`、`xit\(`、`xdescribe\(`、`@pytest\.mark\.(skip|skipif|xfail)`、`unittest\.skip`、`t\.Skip\(`）及测试函数声明删除（且无同名替换），命中后暂停列改动待人工确认。 |
| **Diff 增量密钥扫描与脱敏** | `FR-S2-07`、`FR-S3-05`、`FR-KER-06` | **只扫本次 Diff 新增行（`+`）**，排除 lockfile 与二进制（杜绝扫出存量老仓历史债与软链依赖）：优先管道喂给 `gitleaks stdin`，兜底对新增行片段运行纯 Python `detect-secrets` 高置信度插件集；日志与报告摘要统一经 `Redactor` 替换为 `[REDACTED]`。 |
| **BASIC 检查** | `FR-S2-06` | 核对全部任务 `COMPLETED` + 仅拦截新增行中的显式占位符（`NotImplementedError`、`todo!()`、`throw new Error("not implemented")`）与新增注释 `TODO:`/`FIXME:` + 实跑 `build`/`lint`/`test`。 |

### 7.2 存量仓库分层测试证据采集（绝不搞挂用户 `test_cmd`）

为在 `test-report.yaml` 中产出随分支交付的最小证据，同时避免篡改用户自定义脚本导致命令报错，采用三层采集策略：
1. **显式配置优先**：若 `.agentforge/config.yaml` 指定了项目既有的测试报告格式与输出路径，直接解析；
2. **白名单直接命令免插件采集**（仅当命令为无 Shell 包装的直接测试调用时附加原生参数）：
   - `pytest` → 附加 `--junitxml <tmp_xml>`（`junitparser` 解析）；
   - `go test` → 附加 `-json`（纯 Python 30 行直解 Go JSON 事件流，免转 XML）；
   - `vitest` → 附加内置 `--reporter=junit --outputFile <tmp_xml>`（`junitparser` 解析）；
   - `jest` → 附加原生免插件 `--json --outputFile <tmp_json>`（纯 Python 解析）；
3. **兜底原样执行（`parse_mode: raw_output`）**：遇到 `npm test`、`make test`、自定义 shell 脚本或其他语言时**一字不改原样运行**，采集 `verified_commit_sha`、执行命令、退出码、耗时与脱敏后的关键结果摘要（上限 4 KB）。
4. **证据充分性与 `Unverifiable` 引擎确定性判定规则**：
   - 严格区分「测试命令执行成功（退出码 0）」与「某条 AC 具备可核验的测试证据」，**明确允许两种结果同时出现**（例如：“测试命令通过；`AC-003`（订单退款）缺少可核验证据”）；
   - 引擎在准出门禁中确定性复核每条被 `S3-Audit` 标为 `Verified` 的 AC：其绑定的测试用例/断言标识必须在 `test-report.yaml` 的结构化 `cases[]` 中存在且状态为通过；**当 `parse_mode == 'raw_output'`（缺少可定位的具体用例 `cases[]`）或 `cases[]` 中找不到对应通过用例时，引擎强制将该 AC 判定为 `Unverifiable`**（绝不凭 Agent 仅阅读 ≤ 4 KB 摘要就放行 `Verified`）；
   - 若 `Unverifiable` 命中**必选 AC**，准出门禁直接阻断交付，并在报告与终端/Web 中明确告知用户可在 `.agentforge/config.yaml` 中配置的测试报告格式与输出路径（例如 JUnit XML、Jest JSON、Go `-json` 或直接测试命令），补齐结构化证据后重验。

### 7.3 报告两行首页与双检有效性规则

- **两行首页（`delivery-summary.md` & `acceptance-report.md`）**：固定展示 `本次检查`（明确区分是否检查需求覆盖）、`本次结果`（如实反映通过或具体失败项——包含“测试命令通过但存在必选 AC 为 `Unverifiable`”的并存结果及测试报告补配提示）及 `verified_commit_sha`（含送验提交 `submitted_commit_sha`）。
- **报告归档免重验双检**：仅当 `verified_commit_sha..HEAD` 之间所有提交均满足 ① Trailer 含 `AgentForge-Commit-Kind: report-archive` **且** ② `git diff --name-only verified_commit_sha..HEAD` 全部路径严格落在报告文件白名单（`findings.yaml`、`test-report.yaml`、`acceptance-report.yaml` 及引擎渲染的 `*.md`，**不含 `verification-rules.yaml` 与任何项目文件**）时，当前报告保持有效；否则自动标 `stale` 提示重验。

---

## 8. V1 本地 Web 控制台设计（`af ui`）

### 8.1 运行模式与安全边界

- **启动方式**：`af ui [--port 8765] [--no-open]` 仅监听 **`127.0.0.1`**，免账号鉴权。
- **本机防 CSRF 保护**：每次启动生成随机一次性 `session_token` 注入前端页面，所有写接口（`POST`/`PUT`/`DELETE`）强制校验 `Origin` 仅允许 `http://127.0.0.1:<port>` / `http://localhost:<port>` 及 `X-AF-Token` 头。
- **草稿路径安全**：`PUT /api/runs/{run_id}/artifacts/{rel_path}` 强制 `Path.resolve()` 规范化并校验路径严格位于当前 Run 的 `integration` Worktree `.agentforge/runs/<run-slug>/` 内（拦截 `../` 穿越），仅允许在对应门禁暂停态编辑当前草稿，保存即触发 Schema 校验（禁止编辑任何已冻结文件）。
- **静态打包内嵌**：开发态 `web/` 下 `pnpm dev` 代理 `/api` 到本地 FastAPI；发布态 `pnpm build` 输出至 `src/agentforge/ui_dist/` 随 Python wheel 打包，**终端用户免装 Node.js**。

### 8.2 统一控制面 HTTP + SSE 接口（全逻辑标识，无本机绝对路径）

| 方法与路径 | 控制面操作 | 说明 |
| --- | --- | --- |
| `GET /api/doctor` | 能力预检 | 返回项目信息、Git 健康度与 Claude Code / Codex 完整 `CapabilityMatrix`。 |
| `GET /api/runs` / `POST /api/runs` | 列表 / `create_run` | 查看所有并行与历史 Run；传入 `project_id`、`entry_mode`、`hitl_mode`、需求文本或手写方案正文、可选 `base_ref` 启动新 Run。 |
| `GET /api/runs/{run_id}` | `get_status` | 返回三阶段与波次 DAG 状态、全部 `InvocationRecord`（调用退出状态与门禁验收分开展示）、费用耗时、待处理交互。 |
| `GET /api/runs/{run_id}/events` | 跨进程 SSE | 直接 tail 脱敏 `events.jsonl(seq)` 推送进度与日志（支持 `Last-Event-ID` 断线重连），CLI 发起的 Run 同样实时可见。 |
| `POST /api/runs/{run_id}/clarify` | `clarify` | 提交澄清选择生成 `decisions.yaml` 并唤醒。 |
| `GET` / `PUT /api/runs/{run_id}/artifacts/{rel_path}` | 查看 / 门禁微调 | 查看产物；仅门禁暂停态允许编辑草稿并实时校验。 |
| `GET /api/runs/{run_id}/diff` | Diff 查看 | 返回 `base_commit_sha..HEAD` 变更文件与统一 Diff。 |
| `POST /api/runs/{run_id}/findings/{fnd_id}/waive` | 豁免 Major | `standard` 模式下记录 `waiver_reason` 豁免 `Major` Finding。 |
| `POST /api/runs/{run_id}/approve` / `reject` / `resume` / `cancel` | 状态控制 | 批准（离开前强制重跑对应门禁全套校验）、打回、恢复（先抢 `run.lock` 再按暂停原因跑 `Reconciler`）、协作取消（写 `cancel_requested_at`，不抢锁；未确认子进程退出时返回 `CANCEL_PENDING_CLEANUP`）。 |

### 8.3 V1 极简 5 页面布局

1. **总览与发起页（Overview）**：`doctor` 能力矩阵灯牌、并行/历史 Run 列表、表单发起新需求。
2. **流水线与 Task DAG 监控页（Pipeline）**：三阶段进度条 + 波次 DAG 卡片（分开显示调用退出原因与门禁状态，支持展示「执行器可能卡住」与「任务已停止调度，进程清理待确认」状态）+ 底部折叠 SSE 脱敏实时日志与 `invocation_id` 明细 + 取消/Resume 按钮。
3. **澄清与审批工作台（Workbench）**：卡片式点选澄清问题（高亮推荐项）；审批暂停态分栏渲染预览与源码微调、一键批准或附批注打回。
4. **Diff 与 Findings 审阅页（Review）**：文件树 + 高亮 Diff；右侧 CR Findings 与复审轨迹，支持标准模式豁免 `Major`。
5. **准出报告与追溯页（Report）**：置顶两行结论（`本次检查` / `本次结果`）和 `verified_commit_sha`（及是否过期）；按 `AC-*` 展开直达 `TASK-*`、Commit SHA 和最小测试证据（证据不足标 `Unverifiable` 时展示报告配置指引）。

---

## 9. 测试与兼容验证策略

| 测试层级 | 覆盖重点 | 核心验收用例 |
| --- | --- | --- |
| **1. 确定性内核单测** | Strict Schema 净化、Markdown 锚点校验、DAG 与同波文件重叠、同目录测试放行、防退化（仅测试文件）、Diff 新增行密钥扫描、分层测试解析与证据充分性、错误签名、命令探测 | ① 业务代码 `query.skip(10)` 不误报，测试文件新增 `it.skip`/`t.Skip`/`@pytest.mark.skip` 或删测试函数必拦截；② 同目录允许新增 `service_test.go` 同时拦截改 `service.go`；③ Diff 密钥扫描不误报老代码存量假密钥；④ 连续 2 次同错误签名提前熔断；⑤ 审批修改 `tasks.yaml` 引入环后离开门禁被全量 Plan Gate 拦住；⑥ **`raw_output` 证据不足拦截**：测试命令退出码为 0 但缺少结构化 `cases[]` 匹配时，对应必选 AC 被引擎强制判为 `Unverifiable`、准出门禁阻断并输出可配置测试报告指引。 |
| **2. 适配器离线回放兼容测试（M2 必建）** | 每家 CLI 脱敏真实样本（`tests/fixtures/cli_outputs/`） | 覆盖 4 类必测样本：**① 正常完成、② 报错退出、③ 续聊响应（同步验证费用字段语义）、④ 未知事件与超 64KB 单行 JSON 帧**；确保前向兼容、首事件落盘 `session_id`、无 `LimitOverrunError`。 |
| **3. 真实 Git 仓 + 控制面集成测试（MockAdapter）** | 三阶段主链路、多需求并发与系统文件锁、波内先完先合、任务侧解冲突、只读双层核对、两阶段跨进程取消、`events.jsonl` SSE、报告归档双检 | ① **文件锁防双执行器**：两需求并行互不锁；将同一需求的原执行器用 `SIGSTOP` 暂停超过 15 秒，期间通过 CLI/Web 点击 `resume` 被 `fcntl.flock` 立即拒绝（允许显示“可能卡住”），随后 `SIGCONT` 唤醒原执行器，断言全过程始终只有一个执行器有权写该任务；② **取消两阶段确认（正常 + 无法确认退出）**：除正常跨进程 `cancel` 优雅退出并回收 Worktree 外，再覆盖一次**脱离 PGID（`setsid`）且仍占用 Worktree 的子进程**触发超时，断言 Run 进入 `CANCEL_PENDING_CLEANUP`（「任务已停止调度，进程清理待确认」）、Worktree **未被删除**，直到该进程终止复检通过后才回收并转为 `CANCELED`；③ 模拟 `integration` 冲突后在任务 Worktree 解决再 Squash，且无残留 `SQUASH_MSG`；④ **波内先完先合边界**：同波任务 A 成功合入、任务 B 失败，断言 A 成果保留在集成分支，同时下一波不得启动、整次需求不能准出；⑤ 只读临时 Worktree 变脏立刻强阻断，主目录变动提示清单并支持人工确认放行；⑥ 归档提交夹带 `verification-rules.yaml` 改动时报告正确标 `stale`。 |
| **4. 崩溃注入与幂等恢复测试（PRD P0-2 & §7.2）** | Squash 提交后 SQLite 更新前强杀、二次返工撞车、审批草稿中断保护、人工无效修复复验、任务侧人工解冲突保护 | ① `git commit` 后、`SQLite UPDATE` 前强杀，**连续执行两次 `resume`**，断言仅 1 次合并、不重跑 Agent、后续门禁照常执行；② 第 2 轮返工提交前崩溃，验证按 `merge_id` 不会误命中第 1 轮旧提交；③ **审批草稿中断后仍在**：用户在 `PAUSED_HITL` 修改 `tasks.yaml` 尚未批准即关闭程序，**连续两次 `resume`**，断言草稿修改仍在、未被 `reset`/`clean`，且批准离开前仍强制重跑全量 Plan Gate；④ **人工修复无效仍会失败**：测试失败进入 `ESCALATED` 后，故意提交一个未修好问题的改动再 `resume`，断言步骤先进入 `PENDING_REVERIFY`、局部计数清零（`cross_stage_rollbacks` 不清零）并重新执行原失败测试，**再次报告同一测试失败**、绝不误标 `COMPLETED`；提交有效修复后再 `resume` 复验通过才继续；⑤ **人工未提交/任务侧解冲突保护**：`ESCALATED_CONFLICT` 暂停后在任务 Worktree 中手动修改未提交时 `resume` 不删目录并提示先提交，提交后再 `resume` 重跑任务自检通过并合入 `integration`。 |
| **5. 真实 CLI 必测两项（`@pytest.mark.live`）** | 在本机真实 `claude` 与 `codex` 二进制上执行 | **必测 ① 只读保护**：跑只读审查（含验证 Claude `StructuredOutput` 与 Codex `-c 'mcp_servers={}'`），断言交回报告的同时临时 Worktree、主工作目录与受保护分支引用 100% 未被修改；<br>**必测 ② 取消无残留子进程**：让 Agent 在任务 Worktree 中启动长耗时后台测试进程（明确覆盖同 PGID 的 `nohup ... &` 后台测试进程，并验证脱离 PGID 场景下不会在进程存活时误删 Worktree），执行协作 `cancel`，断言正常场景下整组退出、系统无孤儿测试进程残留且 Worktree 干净回收。 |

---

## 10. V1 实施里程碑

| 里程碑 | 核心交付 | 验收门槛 |
| --- | --- | --- |
| **M1：骨架 + 控制面 + Git/Store 内核** | `pyproject.toml` 脚手架、`WorkflowController` + `WorkspaceResolver`、`StateStore`（SQLite WAL + `events.jsonl(seq)` + POSIX `fcntl.flock` 文件锁 + 进程身份校验 + 两阶段协作取消）、`GitManager`（集成分支/Worktree/依赖引导/任务侧解冲突/Squash/双层只读核对）、`Reconciler`（按暂停原因分流 + `cycle + merge_id` 定向清理 + 审批草稿保护 + 人工修复 `PENDING_REVERIFY`）。 | 真实 Git 集成测试 + 多需求并行 + `SIGSTOP` 防双执行器 + 两阶段取消（含残留进程保目录）+ P0-2 崩溃注入、审批草稿保护与人工无效修复复验测试全绿。 |
| **M2：公共执行器 + 双适配器 + 兼容测试** | `InvocationRunner`（进程组 + `close_fds` 锁隔离 + 分块无上限读流 + 两阶段协作取消与目录占用核查）、`ClaudeCodeAdapter`、`CodexAdapter`、`CapabilityMatrix`、`af doctor`、全部 Pydantic 契约 + Strict Schema 净化 + 长文档锚点校验 + 自愈循环、离线 4 类回放集。 | 离线回放（含超 64KB 单行与未知事件）全绿；真实 CLI 必测两项（只读保护 + 取消无孤儿进程）通过。 |
| **M3：Stage 2 + `--lite` / `implement` 最小可用闭环** | 完整 Stage 2（基线、Plan/DAG、全量 Plan Gate、波内先完先合、BASIC、Diff Gate、ChangeBundle）、统一 `Clarify` 节点（支持 `--lite` 快速澄清）及 `implement` 手写方案入口。 | 真实存量仓库跑通 `--lite` 与手写方案并产出干净可合并集成分支；同波单任务失败保留已合入成果且阻断下一波。 |
| **M4：Stage 3 质量验证闭环** | 完整 Stage 3（CR、修复局部复审、补测与测试安检/防退化、分层测试最小证据与 `Unverifiable` 确定性判定、分诊、审计、两行首页报告与归档双检）及独立 `verify --base` 入口。 | 标准 / `--lite` / 无规格 `verify` 三种口径、`raw_output` 证据不足阻断与报告过期判定集成测试全绿。 |
| **M5：Stage 1 + 本地 Web 控制台（`af ui`）+ 试点** | 完整 Stage 1（上下文/澄清/PRD/TD/TD 验证/SpecBundle）、跨阶段回退与熔断；`FastAPI + SSE` 路由与 `web/` React 5 页面静态打包内嵌；团队 3~5 个真实存量需求试点。 | `af ui` 免 Node 一键启动跑通完整需求闭环（含 CLI↔Web 事件互通）；达到 PRD 第 10 节 V1 成功指标。 |
