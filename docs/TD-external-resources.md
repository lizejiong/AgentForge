# AgentForge 外部资源治理与产物发布技术设计文档（TD）

| 属性 | 内容 |
| --- | --- |
| **文档编号** | `TD-AF-004` |
| **对应 PRD** | [PRD-AF-004 (`v1.3.0`, Frozen)](./PRD-external-resources.md) |
| **基线架构** | [TD-AF-001 (`v1.1.2`)](./TD.md) · [TD-AF-002（可配置角色）](./TD-roles.md) · TD-AF-003（E2E 验收） |
| **状态** | Draft（待评审，覆盖 Batch 1 + Batch 2 全量协议实现） |
| **运行平台** | Windows 11 原生（Python 3.12 + Job Object）· Docker Linux amd64（POSIX PGID） |
| **CLI 支持矩阵** | `claude-code` · `codex` · `agy` 三家全支持 |

---

## 1. 总体架构与分层落位

### 1.1 依赖增量

在 `pyproject.toml` 核心依赖中新增官方 Python MCP SDK 与异步 HTTP 客户端（供内核直连 `Streamable HTTP` 与 `stdio` MCP Server 及运行本地 Proxy）：

```toml
dependencies = [
    # ... 现有依赖
    "mcp>=1.2.0",
    "httpx>=0.27.0",
]
```

> 移除旧 `McpServerConfig.access: Literal["read_only", "write"]`，所有新增与重构 Pydantic 模型统一启用 `ConfigDict(extra="forbid")`。

### 1.2 按依赖方向分层落位（严格遵守架构守卫）

为避免把底层传输、Run 门禁与 Hub 编排揉进同一个顶层包，并严格遵守 [test_architecture_guardrails.py](../tests/unit/test_architecture_guardrails.py) 的单文件 `<= 500` 行与分层红线，模块按如下层次落位：

```mermaid
flowchart TB
    CLI_SRV["server/_external_routes.py & cli/external.py\n(控制面 HTTP API / CLI 入口)"]
    REQ["requirements/_external_*.py & _publisher.py\n(Hub 域: prod 资格与提单 / Outbox 发布 / 共享 test 租约)"]
    CTRL_ENG["control/_external_actions.py & engine/workflow.py\n(Run 域控制与恢复调度)"]
    GATE["external_gate/\n(Wave 声明归并 / 静态安检 / ExternalChangeGate / 异步对账补偿)"]
    STG["stages/_stage2_gates.py & stage3.py\n(离线检查 / 外部门禁 / 环境验证 / 契约复核)"]
    ADAPT["adapters/ (claude_code / codex / agy / runner)\n(环境变量白名单 / 同环境 stdio Proxy 挂载)"]
    MCPRT["mcp_runtime/\n(SecretBroker / 内核 MCP Client / 受信 stdio Proxy / Mock Server)"]
    KERN["kernel/ (process / redactor / external_store / reconciler)"]
    CFG_CTR["config/ (schema / secrets / loader / roles) & contracts/ (external / impl / verify)"]

    CLI_SRV --> REQ
    CLI_SRV --> CTRL_ENG
    REQ --> CTRL_ENG
    REQ --> GATE
    REQ --> MCPRT
    CTRL_ENG --> STG
    CTRL_ENG --> GATE
    STG --> GATE
    STG --> ADAPT
    GATE --> MCPRT
    GATE --> KERN
    ADAPT --> MCPRT
    ADAPT --> KERN
    MCPRT --> KERN
    MCPRT --> CFG_CTR
    KERN --> CFG_CTR
```

### 1.3 新增模块清单与既有大文件拆分计划

**1. `tests/unit/test_architecture_guardrails.py` 需先行更新的层级规则**：

| 新增顶层包 | 禁止导入外部框架 | 禁止导入内部包 |
| --- | --- | --- |
| `mcp_runtime` | `WEB_AND_CLI_FRAMEWORKS` | `adapters`, `stages`, `engine`, `control`, `requirements`, `reviews`, `external_gate`, `server`, `cli` |
| `external_gate` | `WEB_AND_CLI_FRAMEWORKS` | `adapters`, `stages`, `engine`, `control`, `requirements`, `reviews`, `server`, `cli` |

同时将 `external_gate` 加入 `contracts`、`config`、`kernel`、`prompts`、`adapters` 的 `FORBIDDEN_INTERNAL_IMPORTS`，确保单向依赖不可逆转。

**2. 既有触顶文件的零超限拆分方案**（绝不提高 `LEGACY_SIZE_BUDGETS`）：

| 既有文件（当前/预算） | 拆分方式 |
| --- | --- |
| `stages/stage2.py` (`1135/1135`) | 将 `_run_basic_and_diff_gates` 与 `_run_rework_round` 拆至 `stages/_stage2_gates.py`（`<= 450` 行），在其中实现离线检查 / `ExternalChangeGate` / 环境验证解耦，同时大幅降低 `stage2.py` 行数预算。 |
| `kernel/store.py` (`693/696`) | 新增 `kernel/external_store.py`（`<= 400` 行），共用同一 `<repo>/.agentforge/state/agentforge.db` 路径与 WAL 短事务模式，不向 `kernel/store.py` 塞新表。 |
| `control/controller.py` (`1020/1025`) | 新增 `control/_external_actions.py`（`<= 300` 行）承接 `external_change_approval` 的批准、驳回、临时凭证内存透传与恢复调度。 |
| `server/managed_config.py` (`526/526`) | 新增 `server/_external_routes.py`（`<= 400` 行）注册独立 Router 至 `server/app.py`，不修改 `managed_config.py` 体积。 |
| `stages/stage3.py` (`990/990`) | 将 `S3-Fix`/重验入口外部契约复核与漂移证据组装委托给 `external_gate/contract_guard.py`，并拆出辅助格式化函数使 `stage3.py` 严格不超预算。 |

**3. 全量新文件清单（每个文件强制 `<= 500` 行）**：
- `src/agentforge/config/secrets.py`：纯静态明文凭证校验原语（供 `config` 与 `e2e` 共用）
- `src/agentforge/contracts/external.py`：外部变更、预演、回执、信源引用、漂移观测、发布记录 Pydantic 契约
- `src/agentforge/mcp_runtime/protocol.py`：标准 MCP 工具名常量、JSON Schema、错误码枚举
- `src/agentforge/mcp_runtime/secrets.py`：`SecretBroker`、Agent 环境变量白名单、HTTP Header 渲染、`Redactor` 联动
- `src/agentforge/mcp_runtime/client.py`：内核异步 MCP Client（`stdio` + `Streamable HTTP`，接入 `kernel.process.spawn`）
- `src/agentforge/mcp_runtime/proxy.py`：受信 `stdio` MCP Filtering Proxy（`python -m agentforge.mcp_runtime.proxy`）
- `src/agentforge/mcp_runtime/mock_server.py`：全品类无凭证离线 Mock MCP Server（知识库/Wiki/RAG/DB/配置/权限/翻译/工单）
- `src/agentforge/kernel/external_store.py`：单仓 `agentforge.db` 外部变更表读写
- `src/agentforge/external_gate/manifest.py`：Wave 分 Task 声明收集、确定性归并、去重与冲突检测
- `src/agentforge/external_gate/static_checks.py`：内置静态安检规则
- `src/agentforge/external_gate/gate.py`：`ExternalChangeGate` 核心门禁
- `src/agentforge/external_gate/reconciler.py`：异步外部对账（`af_get_apply_status`）与统一补偿/回滚
- `src/agentforge/external_gate/contract_guard.py`：`S3-Fix` / 人工救火 / `reverify` / 联调回派外部契约一致性守卫
- `src/agentforge/requirements/_external_store.py`：Hub `requirements.db` 外部表 DDL 与 CRUD
- `src/agentforge/requirements/_external_lease.py`：共享 `test` 物理目标租约与 E2E/验收快照绑定
- `src/agentforge/requirements/_external_prod.py`：`prod` 提单资格判定、预演、提单与 `revise` 旧工单处置
- `src/agentforge/requirements/_publisher.py`：`ArtifactPublisher` Outbox、白名单摘要渲染、密级/ACL 校验、领取租约
- `src/agentforge/control/_external_actions.py`：单仓外部变更审批/驳回控制器扩展
- `src/agentforge/server/_external_routes.py`：REST API 路由
- `src/agentforge/cli/external.py`：CLI 外部资源与发布命令集

---

## 2. 配置 Schema、组织上限合并与环境变量白名单

### 2.1 配置数据结构（`config/schema.py` & `config/secrets.py`）

#### 1. 静态凭证校验原语（`config/secrets.py`）
从 `e2e/config.py` 抽离并强化：
- `reject_url_credentials(value: str, field_name: str) -> str`：禁止 `scheme://user:pass@host`（扩展支持 `https?`、`mysql`、`postgres`、`redis`、`amqp` 等任意 scheme）。
- `reject_sensitive_kv(mapping: dict[str, str], field_name: str) -> dict[str, str]`：拒绝键名命中 `(SECRET|TOKEN|PASSWORD|PASS|COOKIE|API_KEY|PRIVATE_KEY|CREDENTIAL|AUTH)` 或值命中明文凭证模式的配置落盘。
- `validate_env_var_name(name: str) -> str`：仅允许 `^[A-Za-z_][A-Za-z0-9_]*$`。

#### 2. 组织级 MCP Provider 注册（`org-config.yaml` 独占上限）

```python
OperationKind = Literal["read", "stateless", "mutation"]
CredentialScope = Literal["read", "test_apply", "prod_ticket", "publish"]
ResourceCategory = Literal[
    "knowledge_base", "wiki", "rag", "git_docs",
    "database", "config_center", "iam", "i18n", "ticket_platform",
]
ProdTicketTrigger = Literal["on_pr_merged", "on_pr_opened"]


class McpOperationSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: OperationKind
    timeout_sec: int | None = Field(default=None, ge=1, le=300)
    max_calls_per_step: int | None = Field(default=None, ge=1, le=100)
    redact_fields: list[str] = Field(default_factory=list)


class CredentialBindingRef(BaseModel):
    """Non-secret reference to runtime env vars or interactive ephemeral prompt keys."""
    model_config = ConfigDict(extra="forbid")

    env_vars: list[str] = Field(default_factory=list)        # 仅变量名，严禁明文值
    http_headers: dict[str, str] = Field(default_factory=dict)  # 如 {"Authorization": "Bearer ${KB_READ_TOKEN}"}
    allow_ephemeral_prompt: bool = False                     # 是否允许审批时临时弹窗输入


class McpProviderConfig(BaseModel):
    """Organization-level upper-bound MCP Provider declaration."""
    model_config = ConfigDict(extra="forbid")

    transport: Literal["stdio", "http"] = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None                                   # 经 reject_url_credentials 校验
    categories: list[ResourceCategory] = Field(min_length=1)
    operations: dict[str, McpOperationSpec] = Field(min_length=1)
    credentials: dict[CredentialScope, CredentialBindingRef] = Field(default_factory=dict)
    default_timeout_sec: int = Field(default=15, ge=1, le=300)
    max_response_bytes: int = Field(default=65_536, ge=1024, le=512_000)
    kb_stale_days: int = Field(default=180, ge=7, le=3650)
    supports_lease: bool = False
```

#### 3. 项目级逻辑资源绑定（`BusinessProject.external_resources`）

```python
class EnvTargetBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    physical_target_key: str             # 规范化物理标识，如 "nacos://test-cluster/ns-orders"
    params: dict[str, str] = Field(default_factory=dict)  # 经 reject_sensitive_kv 校验
    approval_policy: Literal["hitl", "auto_low_risk"] = "hitl"
    isolation_mode: Literal["isolated", "shared_lease"] = "isolated"


class PublicationPolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    data_classification: Literal["public", "internal", "restricted"] = "internal"
    destination_acl: str = ""            # 目的地可见范围标识，如 "team:orders-rd"
    allow_full_td: bool = False          # 默认仅白名单摘要
    allow_external_change_details: bool = False
    allow_on_spec_frozen: bool = True
    allow_on_delivery_accepted: bool = True


class ProjectExternalResource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource_id: Identifier              # 如 "order_db", "nacos_config", "feishu_wiki"
    provider_id: Identifier              # 必须存在于组织级 mcps
    category: ResourceCategory
    description: str = ""
    allowed_operations: list[str] | None = None  # 只能是组织层 operations 的子集
    test: EnvTargetBinding | None = None
    prod: EnvTargetBinding | None = None
    publication: PublicationPolicyConfig | None = None


class ProjectExternalGovernanceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resources: dict[str, ProjectExternalResource] = Field(default_factory=dict)
    prod_ticket_trigger: ProdTicketTrigger = "on_pr_merged"
    agent_env_allowlist: list[str] = Field(default_factory=list)  # 非敏感运行变量名白名单
```

#### 4. 单仓配置与组织上限防扩权校验（`config/loader.py`）
- 单仓 `.agentforge/config.yaml` 中**禁止**定义或覆写 `agent.mcps.<provider>.command`、`args`、`url`、`credentials`、`operations`（新增或扩大权限）。
- 在 `load_config_with_layers()` 合并 `project` 与 `repo` 层前新增 `_enforce_org_mcp_ceiling(org_mcps, layer_agent, layer_name)`：
  - 若 `project` 或 `repo` 层出现 `agent.mcps` 新增未在组织层注册的 Provider，或试图修改入口/地址/凭证/新增 Operation → 立即抛出 `ConfigPrivilegeEscalationError`；
  - 仓库层仅允许通过 `project.external_resource_ids: list[str]` 引用本项目已绑定的逻辑资源，以及通过 `agent.roles.<role>.resource_overrides` 对工具集做**交集缩减**。

#### 5. 离线检查与环境验证命令配置（`ProjectCommandsConfig` 扩展）
为消除 `BASIC` 跑 `project.test` 导致的顺序死锁，在 `ProjectCommandsConfig` 新增可选字段：
```python
offline_test: Argv | None = None  # 不依赖共享外部环境的纯单测命令（可选）
```
运行规则：
- 若本仓本次 Run **不存在**待生效的 `external_changes`：保持原样运行 `build` / `lint` / `test`；
- 若存在待生效的 `external_changes`：
  1. `apply` 前离线门禁运行：`build` + `lint` + `offline_test`（若配置）+ `placeholder` + `DiffGate` + 外部变更静态安检；
  2. `ExternalChangeGate (test)` 审批并 `direct_apply` 生效；
  3. `apply` 后环境验证门禁**必跑** `project.test`（阻断性不变），随后执行 `S2-PublishChange`。

### 2.2 按「入口 × 步骤 × 角色 × 读写模式」有效授权表（`config/roles.py`）

将原有静态 `ResolvedRole.mcps` 升级为 `RoleResolver.resolve_for_step(role_name, *, entry_mode, step_key, mode, bound_resources)`：

| 入口 / 步骤 | 角色 | 允许 Operation | 知识库默认挂载 | 备注 |
| --- | --- | --- | --- | --- |
| `R-Analyze` / `R-TD` / `S2-LiteClarify` / `S2-Plan` | `analyst` / `planner` | 仅 `read` | **开启**（`standard` 必配资源；`lite` 按需） | 只读步骤严禁 `stateless` 与 `mutation` |
| `S2-Task` / `S2-Rework` / `S3-Fix` / `S3-TestGen` | `coder` / `fixer` / `testgen` | `stateless` + 非知识库 `read`（若显式授权） | **默认关闭** | 防止过期 Wiki 干扰冻结 PRD/TD；严禁 `mutation` |
| `S3-CR` / `S3-Triage` / `S3-Audit` / `R-IntegrationTriage` | `reviewer` / `auditor` | 仅 `read` | **排障按需开启**（`S3-Triage`、`R-IntegrationTriage`） | 核对 `test` 实时状态与排障手册 |
| `verify` 模式任意步骤 | `reviewer` / `auditor` / `fixer` | 仅 `read` | 排障按需 | 禁止外部写入与文档发布 |

**会话指纹与撤权校验**：
- `ResolvedRole.session_fingerprint` 升级为：
  `f"{self.cli}|{self.model or ''}|{self.reasoning_effort or ''}|{effective_mcp_policy_sha256[:16]}"`
  其中 `effective_mcp_policy_sha256` 对「已授权 Provider ID + 目标 `physical_target_key` + 精确允许工具列表 + 组织策略版本号」做规范化 JSON SHA-256。
- 任意权限撤回、目标切换或工具集变更均自动触发新会话，并在 `WorkflowEngine.execute_run()` 恢复前复核当前组织策略。

### 2.3 Agent 子进程环境变量白名单（`mcp_runtime/secrets.py`）

`SecretBroker.build_agent_env(cli_name, extra_allowlist)` 替代 `adapters/runner.py:188` 的 `os.environ.copy()`：
- **基础 OS 白名单**：
  - Windows：`SYSTEMROOT`, `COMSPEC`, `WINDIR`, `PATH`, `PATHEXT`, `TEMP`, `TMP`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, `HOMEDRIVE`, `HOMEPATH`, `PYTHONUTF8`, `SSL_CERT_FILE`, `NODE_EXTRA_CA_CERTS`, `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`
  - POSIX：`PATH`, `HOME`, `USER`, `LOGNAME`, `TMPDIR`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TERM`, `SSL_CERT_FILE`, `NODE_EXTRA_CA_CERTS`, `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`
- **CLI 自身运行认证白名单（仅按当前 `cli_name` 注入）**：
  - `claude-code`：`ANTHROPIC_API_KEY`, `ANTHROPIC_BASE_URL`, `CLAUDE_*`（排除命中外部凭证名）
  - `codex`：`OPENAI_API_KEY`, `CODEX_API_KEY`, `OPENAI_BASE_URL`, `CODEX_HOME`
  - `agy`：`GEMINI_API_KEY`, `GOOGLE_API_KEY`, `AGY_*`
- **强制剔除集合**：扫描组织配置中所有 `credentials` 声明的 `env_vars`（尤其是 `test_apply` / `prod_ticket` / `publish` 作用域）以及项目/E2E 敏感键，从 Agent 进程环境中**无条件删除**。
- **Proxy 独立凭证通道**：Proxy 进程读取上游 `read`/`stateless` 凭证时不经由 CLI 命令行参数，而是通过**独立的一次性受保护 env 文件（`0600`、Proxy 读取后立即 unlink）或内存管道**获取，并立即注册进 Proxy 内部 `Redactor(extra_secrets=...)`。

---

## 3. 受信 `stdio` MCP Filtering Proxy 与三家 CLI 集成

### 3.1 Proxy 进程架构与生命周期

```mermaid
sequenceDiagram
    participant Runner as InvocationRunner
    participant CLI as External CLI (claude / codex / agy)
    participant Proxy as agentforge.mcp_runtime.proxy (stdio)
    participant Up as Upstream MCP Provider (stdio / Streamable HTTP)

    Runner->>Runner: 1. 生成 proxy_policy_<inv>.json (0600, 仅含授权工具/目标/限额)
    Runner->>Runner: 2. 生成一次性凭证信封 proxy_cred_<inv>.json (0600, 仅 read/stateless 凭证)
    Runner->>CLI: 启动 CLI (白名单 env, 无外部凭证; 配置 MCP 指向 python -m agentforge.mcp_runtime.proxy)
    CLI->>Proxy: 按 MCP stdio 规范拉起 Proxy 子进程 (stdin/stdout 仅承载 JSON-RPC)
    Proxy->>Proxy: 启动即读取并立即删除 proxy_cred_<inv>.json (仅留内存 + 注册 Redactor)
    CLI->>Proxy: tools/list
    Proxy->>Up: 懒连接上游 (stdio 经 kernel.process.spawn; HTTP 经 SecretBroker 渲染 Header)
    Up-->>Proxy: 完整工具列表
    Proxy-->>CLI: 仅返回白名单授权工具子集 (物理隐藏所有 mutation 与未授权工具)
    CLI->>Proxy: tools/call(tool_name, arguments)
    Proxy->>Proxy: 校验工具白名单 + 目标 resource_ref + 次数限额 + 参数边界
    Proxy->>Up: 转发调用 (带独立 timeout_sec)
    Up-->>Proxy: 原始返回
    Proxy->>Proxy: Redactor 脱敏 + max_response_bytes 截断 + KB 附着 reference_only/staleness_warning
    Proxy-->>CLI: 净化后的安全返回
    CLI->>Proxy: 关闭 stdin (EOF) 或超时/取消终止 CLI 进程树
    Proxy->>Up: finally 回收所有上游 stdio 后代进程 (Job Object / PGID) 并退出
```

**关键实现细节**：
1. **Windows & Docker 可执行入口**：
   - 使用 `resolve_argv([sys.executable, "-m", "agentforge.mcp_runtime.proxy", "--policy", str(policy_path)])`；
   - Windows 原生下 `sys.executable` 为直接可执行的 `python.exe`（非 `.cmd`/`.bat`），Docker 下为镜像内 `/app/.venv/bin/python`；
   - Proxy 的 `stdout` 严格保留给 MCP JSON-RPC 帧，所有调试/错误日志只写 `stderr` 或脱敏审计日志文件，防止破坏协议流。
2. **安全方法白名单**：Proxy 除 `initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call` 外，默认拒绝未授权的 `resources/*`、`prompts/*`、`sampling/*` 等 MCP 方法（避免通过资源 URI 绕过工具权限）。
3. **三家 CLI 适配器改造要点**：
   - **`ClaudeCodeAdapter`**（[claude_code.py](../src/agentforge/adapters/claude_code.py)）：
     - 有授权外部工具时，生成的 `claude_mcp_config.json` 中仅包含 1 个受管本地 `stdio` Server `af_proxy`（或在按资源分组时每个代理入口均指向受管 Proxy），传入 `--mcp-config <path> --strict-mcp-config`，并显式设置 `--allowedTools` 包含精确工具名；
     - `detect_capabilities()` 增加检测企业受管配置冲突（存在系统级 `managed-mcp.json` 且导致 `--strict-mcp-config` 退出时标记 `mcp_scoping=False` 并返回清晰阻断原因）。
   - **`CodexAdapter`**（[codex.py](../src/agentforge/adapters/codex.py)）：
     - `-c mcp_servers={...}` 仅指向本地 `stdio` Proxy（**彻底移除把宿主机敏感 env 序列化到 `-c` 命令行参数的旧实现**）；
     - 同步设置 `enabled_tools` 作为二次防御；`codex` 在 `read-only` 与 `workspace-write` 模式下均由客户端进程启动配置好的 `stdio` Proxy，同时保留现有命令沙箱网络隔离测试。
   - **`AgyAdapter`**（[agy.py](../src/agentforge/adapters/agy.py)）：
     - 修正原有 `permissions.deny: ["mcp(*)"]` 与 `allow` 并存触发 Deny 优先的冲突：当存在授权 Proxy 时，仅通过 `--settings` 声明受管 `af_proxy` 且在 `permissions.deny` 中明确禁止非 `af_proxy` 的其他 MCP 来源；
     - 读写模式统一仅连接受信 Proxy，且只在 `read_only` 保持文件/命令禁止 hook；真正防 `mutation` 的第一道硬边界是 Proxy 物理不暴露写工具。

### 3.2 `af doctor --mcp-matrix` 实测探针设计

`af doctor` 新增受控 MCP 实测探针（调用本地无凭证 `mock_server.py` + `proxy.py`）：
1. **启动与加载唯一性验证**：验证目标 CLI 启动成功，且其实际加载的 MCP Server 集合**仅包含** `af_proxy`（排除宿主全局、工作区与插件 MCP）；
2. **正反用例验证**：验证允许的 `mock_read` 可正常调用返回，未授权的 `mock_mutation` 在 `tools/list` 不可见且强制调用返回 `ERR_UNAUTHORIZED`；
3. **跨平台退出回收验证**：验证正常退出、超时、取消、崩溃与子进程持管道 5 种场景下无残留 `proxy.py` / `mock_server.py` 进程（Windows 查 Job Object，POSIX 查 PGID）。

---

## 4. 标准 MCP 工具契约精确 JSON Schema

所有工具错误返回统一结构：
```json
{
  "ok": false,
  "error_code": "ERR_VERSION_CONFLICT",
  "message": "远端配置版本已由 v12 漂移至 v13",
  "retryable": false,
  "details": {}
}
```
标准 `error_code` 集合：`ERR_UNAUTHORIZED`、`ERR_INVALID_PARAMS`、`ERR_NOT_FOUND`、`ERR_VERSION_CONFLICT`、`ERR_STATIC_POLICY_BLOCKED`、`ERR_LEASE_CONFLICT`、`ERR_IDEMPOTENCY_CONFLICT`、`ERR_NOT_REVERSIBLE`、`ERR_ACL_DENIED`、`ERR_UPSTREAM_TIMEOUT`、`ERR_INTERNAL`。

### 4.1 知识库读契约（`read`）

- **`af_kb_search`**
  - 入参：`{ "resource_ref": object, "query": string, "scope"?: string, "top_k"?: int (1..20, default 5), "include_deprecated"?: bool (default false) }`
  - 出参：
    ```json
    {
      "ok": true,
      "items": [
        {
          "doc_id": "DOC-1024",
          "title": "订单退款业务规则",
          "source_type": "wiki",
          "doc_status": "published",
          "doc_version": "v7",
          "updated_at": "2026-06-01T10:00:00Z",
          "acl_scope": "team:orders",
          "external_url": "https://wiki.internal/doc/1024",
          "snippet": "..."
        }
      ]
    }
    ```
- **`af_kb_fetch`**
  - 入参：`{ "resource_ref": object, "doc_id": string }`（也支持 `doc_url`，由 Provider 解析并校验属于该 `resource_ref` 的允许范围与 ACL）
  - 出参：同上单篇结构 + `"markdown_content": string`。
- **Proxy 自动封装**：过滤 `doc_status != "published"`（除非显式且允许）、按 `kb_stale_days` 注入 `"staleness_warning": bool` 与 `"trust_level": "reference_only"`。

### 4.2 外部状态变更契约（`inspect`: `read`；其余 `mutation`）

- **`af_inspect`**（`read`）
  - 入参：`{ "resource_ref": object, "target_objects"?: string[] }`
  - 出参：`{ "ok": true, "current_version": string, "observed_at": string, "state_summary": object }`
- **`af_plan`**（`mutation`，仅内核 Dry-Run 调用）
  - 入参：`{ "resource_ref": object, "change_spec": object, "require_snapshot_ref"?: bool }`
  - 出参：
    ```json
    {
      "ok": true,
      "plan_id": "pln_01...",
      "plan_hash": "sha256:...",
      "expected_version": "v12",
      "risk_level": "low | medium | high",
      "reversible": true,
      "snapshot_ref": "snap_pre_01...",
      "static_checks": [
        { "rule_id": "NO_DROP_TABLE", "passed": true, "severity": "blocker", "message": "" }
      ],
      "diff_items": [
        { "target_object": "order.refund.timeout_days", "action": "update", "before": "7", "after": "15" }
      ]
    }
    ```
- **`af_apply`**（`mutation`）
  - 入参：`{ "resource_ref": object, "plan_id": string, "mode": "direct_apply | ticket_submit", "idempotency_key": string, "expected_version": string, "ticket_state"?: "ready | pending_release", "metadata"?: object }`
  - 出参：
    ```json
    {
      "ok": true,
      "apply_status": "applied | ticket_created",
      "snapshot_id": "snap_01...",
      "after_version": "v13",
      "ticket_id": "DBA-20261219-001",
      "ticket_url": "https://dba.internal/tickets/DBA-20261219-001",
      "ticket_status": "pending_approval"
    }
    ```
- **`af_get_apply_status`**（`read` / 内核对账必备）
  - 入参：`{ "resource_ref": object, "idempotency_key": string }`
  - 出参：`{ "ok": true, "status": "not_found | in_progress | applied | partially_applied | failed | unknown", "receipt"?: object, "observed_version"?: string }`
- **`af_rollback`**（`mutation`）
  - 入参：`{ "resource_ref": object, "snapshot_id": string, "idempotency_key": string, "expected_current_version": string }`
  - 出参：`{ "ok": true, "rolled_back": true, "after_version": "v14" }`
- **`af_acquire_lease` / `af_release_lease`**（可选，共享 `test` 环境）
  - 入参：`{ "resource_ref": object, "physical_target_key": string, "owner_id": string, "ttl_sec": int }`
  - 出参：`{ "ok": true, "lease_token": string, "expires_at": string }`

### 4.3 产物发布契约（`mutation`）

- **`af_publish`**
  - 入参：
    ```json
    {
      "resource_ref": {},
      "artifact_key": "lineage_abc:feishu_wiki:prd",
      "title": "[REQ] 订单退款增强",
      "markdown_content": "...",
      "expected_pub_version": 2,
      "existing_external_id": "doc_xyz",
      "data_classification": "internal",
      "acl_scope": "team:orders-rd",
      "metadata": {
        "requirement_id": "req_...",
        "lineage_id": "lineage_abc",
        "revision": 2,
        "milestone": "on_delivery_accepted"
      }
    }
    ```
  - 出参：`{ "ok": true, "external_id": "doc_xyz", "external_url": "https://wiki.internal/...", "pub_version": 2 }`

---

## 5. 双 SQLite 完整 DDL 与既有库升级边界

### 5.1 单仓状态库（`<repo>/.agentforge/state/agentforge.db`）

由 `src/agentforge/kernel/external_store.py` 建表与维护（WAL + `BEGIN IMMEDIATE`）：

```sql
CREATE TABLE IF NOT EXISTS external_change_plans (
    plan_record_id       TEXT PRIMARY KEY,
    run_id               TEXT NOT NULL,
    cycle                INTEGER NOT NULL,
    requirement_revision INTEGER NOT NULL DEFAULT 1,
    candidate_head_sha   TEXT NOT NULL,
    manifest_digest      TEXT NOT NULL,
    payload_digests_json TEXT NOT NULL,
    resource_id          TEXT NOT NULL,
    physical_target_key  TEXT NOT NULL,
    provider_id          TEXT NOT NULL,
    provider_plan_id     TEXT NOT NULL,
    plan_hash            TEXT NOT NULL,
    expected_version     TEXT NOT NULL,
    risk_level           TEXT NOT NULL,
    reversible           INTEGER NOT NULL DEFAULT 0,
    snapshot_ref         TEXT,
    static_checks_json   TEXT NOT NULL DEFAULT '[]',
    diff_json            TEXT NOT NULL DEFAULT '[]',
    approval_status      TEXT NOT NULL, -- PENDING | APPROVED | AUTO_APPROVED | REJECTED | SUPERSEDED | BLOCKED
    approved_by          TEXT,
    approved_at          TEXT,
    approval_digest      TEXT,
    reject_reason        TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ext_plans_run_cycle
    ON external_change_plans (run_id, cycle, resource_id);

CREATE TABLE IF NOT EXISTS external_applied_changes (
    apply_record_id          TEXT PRIMARY KEY,
    run_id                   TEXT NOT NULL,
    cycle                    INTEGER NOT NULL,
    plan_record_id           TEXT NOT NULL,
    resource_id              TEXT NOT NULL,
    physical_target_key      TEXT NOT NULL,
    manifest_digest          TEXT NOT NULL,
    pending_apply_id         TEXT,          -- 写入临界区非空；对账完结后清空
    idempotency_key          TEXT NOT NULL UNIQUE,
    status                   TEXT NOT NULL, -- APPLYING | APPLIED | FAILED_NOT_APPLIED | PARTIALLY_APPLIED | UNKNOWN_PENDING_RECONCILE | ROLLBACK_DONE | ROLLBACK_BLOCKED
    expected_version         TEXT NOT NULL,
    after_version            TEXT,
    reversible               INTEGER NOT NULL DEFAULT 0,
    snapshot_id              TEXT,
    receipt_json             TEXT NOT NULL DEFAULT '{}',
    rollback_idempotency_key TEXT,
    rolled_back_at           TEXT,
    last_error               TEXT,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ext_applied_run
    ON external_applied_changes (run_id, status);
CREATE INDEX IF NOT EXISTS idx_ext_applied_pending
    ON external_applied_changes (run_id) WHERE pending_apply_id IS NOT NULL;
```

### 5.2 全局 Hub 需求库（`$AGENTFORGE_HUB/requirements.db`）

由 `src/agentforge/requirements/_external_store.py` 建表与维护：

```sql
CREATE TABLE IF NOT EXISTS external_prod_changes (
    prod_change_id              TEXT PRIMARY KEY,
    requirement_id              TEXT NOT NULL,
    lineage_id                  TEXT NOT NULL,
    revision                    INTEGER NOT NULL,
    resource_id                 TEXT NOT NULL,
    physical_target_key         TEXT NOT NULL,
    provider_id                 TEXT NOT NULL,
    manifest_digest             TEXT NOT NULL,
    qualification_snapshot_json TEXT NOT NULL,
    provider_plan_id            TEXT,
    plan_hash                   TEXT,
    expected_version            TEXT,
    diff_json                   TEXT NOT NULL DEFAULT '[]',
    pending_apply_id            TEXT,
    idempotency_key             TEXT UNIQUE,
    status                      TEXT NOT NULL, -- PREVIEW | APPROVED | APPLYING | TICKET_CREATED | FAILED | UNKNOWN_PENDING_RECONCILE | SUPERSEDED
    ticket_id                   TEXT,
    ticket_url                  TEXT,
    ticket_state                TEXT,          -- ready | pending_release
    approved_by                 TEXT,
    approved_at                 TEXT,
    approval_digest             TEXT,
    revise_disposition          TEXT,          -- keep | cancel_requested | incremental_needed
    last_error                  TEXT,
    created_at                  TEXT NOT NULL,
    updated_at                  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ext_prod_req
    ON external_prod_changes (requirement_id, resource_id);
CREATE INDEX IF NOT EXISTS idx_ext_prod_lineage
    ON external_prod_changes (lineage_id, revision);

CREATE TABLE IF NOT EXISTS external_publications (
    pub_id                TEXT PRIMARY KEY,
    lineage_id            TEXT NOT NULL,
    requirement_id        TEXT NOT NULL,
    revision              INTEGER NOT NULL,
    destination_id        TEXT NOT NULL,      -- resource_id (wiki / rag / git_docs)
    provider_id           TEXT NOT NULL,
    artifact_type         TEXT NOT NULL,      -- prd_summary | delivery_summary | rag_index
    artifact_key          TEXT NOT NULL,      -- "{lineage_id}:{destination_id}:{artifact_type}"
    pub_version           INTEGER NOT NULL,
    milestone             TEXT NOT NULL,      -- on_spec_frozen | on_delivery_accepted | manual
    content_hash          TEXT NOT NULL,
    published_hash        TEXT,
    data_classification   TEXT NOT NULL,
    acl_scope             TEXT NOT NULL,
    payload_markdown      TEXT NOT NULL,
    status                TEXT NOT NULL,      -- PENDING | PUBLISHING | PUBLISHED | SKIPPED | BLOCKED_POLICY | SUPERSEDED | FAILED
    external_id           TEXT,
    external_url          TEXT,
    lease_owner           TEXT,
    lease_expires_at      TEXT,
    retry_count           INTEGER NOT NULL DEFAULT 0,
    next_retry_at         TEXT,
    last_error            TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    UNIQUE(artifact_key, pub_version)
);
CREATE INDEX IF NOT EXISTS idx_ext_pub_pending
    ON external_publications (status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_ext_pub_req
    ON external_publications (requirement_id, artifact_key);

CREATE TABLE IF NOT EXISTS external_test_leases (
    physical_target_key   TEXT PRIMARY KEY,
    requirement_id        TEXT NOT NULL,
    run_id                TEXT,
    lease_token           TEXT NOT NULL,
    provider_id           TEXT NOT NULL,
    acquired_at           TEXT NOT NULL,
    expires_at            TEXT NOT NULL
);
```

### 5.3 既有 `run-reviews.db` 与升级兼容边界
- `ReviewDatabase` 保持现有 `PRAGMA user_version=3` 迁移结构不变；
- `ConfigurationSnapshot`（[reviews/versions.py](../src/agentforge/reviews/versions.py)）增加可选字段 `external_policy_digest: str | None = None`（默认值 `None`，无缝反序列化既有历史快照）；
- 升级存在旧 `mcps.<name>.access` 字段的仓库配置时，`load_config()` 抛出明确提示错误引导升级到 `operations` 声明，不影响历史已归档的只读审计报告查看。

---

## 6. 核心运行机制详细设计

### 6.1 Stage 1：信源核验、人工贴链接与防 AI 伪造 L1

1. **需求建档与修订支持外部参考链接**：
   - `RequirementRequest` 与 `RequirementRecord` 新增 `lineage_id: str`（首版等于 `requirement_id`，`revise()` 时继承 `record.lineage_id`）和 `external_doc_refs: list[ExternalDocRefInput]`（用户输入 Wiki URL 或 `doc_id` + 可选 `resource_id`）。
   - `_analysis.py` 在 `R-Analyze` 与 `_spec_lifecycle.py` 在 `R-TD` 中：
     - 将用户贴入的 `external_doc_refs` 注入 Prompt，指示 `analyst`/`planner` 必先调用 `af_kb_fetch` 精读；
     - 仅当项目绑定了只读外部资源时，注入极简检索触发规则与单步轮次限制（默认每步最多调用 `af_kb_search` 3 次，同时由 Proxy `max_calls_per_step` 硬拦截）。
2. **`DeliveryPlan` 扩展与防 AI 自批 L1**：
   ```python
   class ClarificationDecisionAudit(BaseModel):
       model_config = ConfigDict(extra="forbid")
       actor: str                        # "web-user" / OS 用户名 / 审批主体标识
       confirmed_at: str
       revision: int
       evidence_refs: list[str] = Field(default_factory=list)

   class Clarification(BaseModel):
       id: str = ""
       category: Literal["ambiguity", "source_conflict"] = "ambiguity"
       conflict_sources: list[str] = Field(default_factory=list)
       question: Text
       recommended: str = ""
       decision: str = ""
       decision_audit: ClarificationDecisionAudit | None = None

   class ExternalReference(BaseModel):
       provider_id: str
       resource_id: str
       doc_id: str
       doc_version: str = ""
       title: str = ""
       usage: str = ""
       observed_at: str = ""
       verification_status: Literal["unverified", "verified_match", "drift_detected"] = "unverified"
       verified_against: str = ""        # 如 "orders@a1b2c3d4" 或 "nacos://test/ns-orders@v12"
   ```
   - **内核强制防伪造**：`R-Analyze` / `R-RepairPlan` 反序列化模型输出的 `DeliveryPlan` 后，内核强制执行 `_strip_model_decisions(plan, existing_plan)`：所有新增或修改的澄清项 `decision` 一律清零、`decision_audit` 一律置 `None`（仅保留此前已由人工审批接口确认过且问题文本未变的澄清项）。
   - **人工拍板接口**：`RequirementController.confirm_clarification(requirement_id, clarification_id, decision, actor, evidence_refs)` 写入 `decision` 与 `decision_audit`。
   - **冻结校验升级**（[requirements/plan.py](../src/agentforge/requirements/plan.py)）：`verify_plan()` 除检查 `decision.strip()` 外，必须校验 `clarification.decision_audit is not None and clarification.decision_audit.revision == record.version`。

### 6.2 Stage 2：Wave 分 Task 声明、确定性归并与门禁解耦

1. **Wave 独立声明与归并**（`external_gate/manifest.py`）：
   - `TaskItem`（[contracts/impl.py](../src/agentforge/contracts/impl.py)）新增 `external_change_targets: list[str] = Field(default_factory=list)`（在 `S2-PlanGate` 中核对同波次两个 Task 不得声明修改同一 `resource_id:target_object`）。
   - 每个 Task 在隔离 Worktree 中只写 `.agentforge/external-changes/<task_id>.yaml`（SQL 等迁移文件写至仓库常规迁移目录并由 `payload_or_path` 引用）。
   - 全部 Task 合入集成分支后，`build_merged_manifest(integration_dir, base_sha, head_sha, project_resources)` 从候选提交重建清单：
     - 校验 `resource_id` 存在于本项目绑定且允许目标操作；
     - 计算每个 `payload_or_path` 文件内容或内联值的 SHA-256（`payload_digests`）；
     - 按 `(physical_target_key, target_object, operation)` 规范化归并：payload 摘要完全相同则幂等去重；同一对象出现不兼容变更则立即返回 `ManifestConflictError` 阻断并指出冲突 Task。
2. **Stage 2 离线检查 → `ExternalChangeGate(test)` → Apply 后环境验证**（`stages/_stage2_gates.py`）：
   - **无外部变更声明**或 **`entry_mode == "verify"`**：跳过门禁，走原有流程；
   - **有外部变更声明**：
     1. **离线门禁**：`build` + `lint` + `offline_test`（若配）+ `placeholder` + `DiffGate` + 外部变更静态安检（`static_checks.py`）；未通过则走 `S2-Rework`；
     2. **预演与审批（`ExternalChangeGate.evaluate_test()`）**：
        - 若 `include_stage3 == False`：仅执行 `af_inspect` + `af_plan` 并落盘预览，跳过 `af_apply`；
        - 调用 `af_inspect` + `af_plan` 生成 `external_change_plans` 记录，计算强绑定审批摘要：
          `approval_digest = sha256(req_rev | run_id | cycle | head_sha | manifest_digest | payload_digests | physical_target_key | expected_version)`；
        - 若需人工审批（默认 `hitl`，或高/中风险、或 `reversible=false`），触发 `ctx.pause_hitl("S2-ExternalChangeGate", ..., extra={"kind": "external_change_approval", "plan_record_ids": [...], "approval_digest": ...})`；
        - 审批恢复时，先复核当前 `HEAD` 与 `manifest_digest` 是否等于 `approval_digest`，再调 `af_inspect` 复核 `current_version == expected_version`；任一不符则置旧计划为 `SUPERSEDED` 并重新预演暂停；
     3. **取证租约与临界区生效**：
        - 若目标资源为 `shared_lease`，先通过 `requirements/_external_lease.py` 获取该 `physical_target_key` 的取证窗口租约；
        - 落盘 `external_applied_changes(status="APPLYING", pending_apply_id=idemp_key)` → 注入当次临时凭证（如有）→ 调用 `af_apply(..., expected_version=...)` → 写入回执并清空 `pending_apply_id`；
     4. **Apply 后环境验证**：运行 `project.test`（必跑阻断）；通过后执行 `S2-PublishChange`，将 `external_changes` 与其 `payload_or_path` 文件摘要一起写入 `ChangeBundleArtifact.files` 做 SHA-256 冻结锚定。

### 6.3 异步外部对账、全路径契约复核与统一补偿

1. **同步 Git 对账 + 异步外部对账两阶段分离**：
   - 保持 [kernel/reconciler.py](../src/agentforge/kernel/reconciler.py) 同步处理 Git Worktree/Commit 逻辑不变；
   - 在 [engine/workflow.py](../src/agentforge/engine/workflow.py) 的 `execute_run()` 中，**在取消分支与恢复主循环之前**先调用 `await ExternalReconciler.reconcile_pending(run)`：
     - 查询 `external_applied_changes WHERE run_id = ? AND pending_apply_id IS NOT NULL`；
     - 逐条调用 `af_get_apply_status(resource_ref, idempotency_key)`：
       - `applied` → 补齐回执与 `after_version`，清空 `pending_apply_id`；
       - `not_found` → 标记 `FAILED_NOT_APPLIED`，清空 `pending_apply_id`；
       - `partially_applied` → 若可逆尝试带 `expected_current_version` 回滚，否则暂停 `PAUSED_HITL`；
       - `unknown` 或临时凭证缺失 → 保持未决状态并暂停 `PAUSED_HITL(kind="external_reconcile_auth")`，保留原 `idempotency_key` 供人工重新授权对账。
2. **全路径外部契约一致性守卫（`external_gate/contract_guard.py`）**：
   - 在 `S3-Fix` 合并后、人工救火提交（`PENDING_REVERIFY`）、显式 `reverify_run()`、以及跨仓联调回派入口，统一重新计算当前集成 HEAD 的 `manifest_digest` 与 `payload_digests`：
     - 若与已生效的 `external_applied_changes` 摘要一致 → 说明仅改了业务代码，外部环境契约未变，直接继续原失败检查重验；
     - 若摘要变化 → 确定性作废旧 `external_change_plans`、递增 `e2e_snapshot_revision` 使旧 E2E 证据失效，重新路由至 `ExternalChangeGate(test)` 审批生效。
3. **跨阶段回退 / 取消统一补偿**：
   - 不局限于当前 `cycle`，按 `run_id` 检索所有 `status == "APPLIED"` 且未回滚的受管变更记录：
     - 跨阶段回退至 Stage 2 时：若新方案仍需保持已生效变更，可记录待下一轮复核；若需回退或取消 Run，则对 `reversible=true` 变更带 `rollback_idempotency_key` 与 `expected_current_version = after_version` 调用 `af_rollback`；遇到 `ERR_VERSION_CONFLICT`（已被他人修改）或 `reversible=false` 则标记 `ROLLBACK_BLOCKED` 并暂停交由环境负责人处理。

### 6.4 共享 `test` 取证窗口与验收快照绑定

扩展 [e2e/models.py](../src/agentforge/e2e/models.py) 的 `E2eAcceptanceSnapshot` 与 `e2e/snapshot.py` 摘要计算：
```python
class E2eAcceptanceSnapshot(BaseModel):
    # ... 现有字段 (repo_versions, test_plan_hash, revision 等)
    external_env_targets: dict[str, str] = Field(default_factory=dict)   # resource_id -> physical_target_key
    external_env_versions: dict[str, str] = Field(default_factory=dict)  # resource_id -> observed current_version
    external_receipt_digests: dict[str, str] = Field(default_factory=dict)  # resource_id -> sha256(receipt)
```
- E2E 启动前：调用 `af_inspect` 采集每个绑定资源的当前版本写入快照，验证匹配已生效回执；
- E2E 结束后：再次调用 `af_inspect` 核验期间未发生漂移；若前后版本不一致或租约丢失，确定性将该次 E2E 结论标记为 `stale` 并附带 `ExternalDriftEvidence`，绝不放行假阳性验收；
- 验收完成或取消后释放 `external_test_leases` 租约。

### 6.5 生产提单独立资格校验与 `revise` 处置（`requirements/_external_prod.py`）

1. **`evaluate_prod_qualification(record, status, project_gov)` 判定逻辑**：
   - 条件 1：需求当前 `status == "accepted"`，且所有必需仓的仓内报告、跨仓联调与 E2E 快照均有效且未过期；
   - 条件 2：当前各必需仓 `deliveries` 齐全，且按 `project_gov.prod_ticket_trigger` 校验：
     - `on_pr_merged`（默认）：每个必需仓须存在**非草稿**远端 PR 已合并回执（通过 `gh pr view --json state,mergeCommit` 校验 `state == "MERGED"`）或可核实的远端合并回执；纯本地 `merge` 且未推送远端或 `draft == True` 的 PR 一律不满足；
     - `on_pr_opened`：每个必需仓须存在 `draft == False` 的已创建远端 PR 回执，此时 `af_apply` 传 `ticket_state = "pending_release"`；
   - 条件 3：各仓最终受验提交的 `external_changes` 归并摘要与待提单预演完全一致。
   - 不满足以上任一条件时，API/UI 仅开放 `preview`（展示缺口清单），禁止执行 `ticket_submit`。
2. **`revise()` 旧生产工单处置**：
   - `RequirementSpecLifecycleMixin.revise()` 创建 v2 时扫描原 `requirement_id` 的 `external_prod_changes`：
     - 处于 `PREVIEW` / `APPROVED` 的未提单项自动置为 `SUPERSEDED`；
     - 处于 `TICKET_CREATED` 的已提单项在 v2 详情页高亮列出，要求负责人在 v2 提交新工单前逐条标记 `revise_disposition`（`keep` / `cancel_requested` / `incremental_needed`）。

### 6.6 受控产物回写引擎（`requirements/_publisher.py`）

1. **同事务入队与触发规则**：
   - `standard` 模式 `approve()` 写入 `approved_at` 时，在同一个 `RequirementStore.connect(write=True)` 事务中扫描已开启 `publication.enabled=True` 且 `allow_on_spec_frozen=True` 的目的地，按 `(lineage_id, destination_id, artifact_type)` 查最大 `pub_version + 1` 插入 `PENDING` 记录；`lite`/`verify` 不自动入队；
   - `on_delivery_accepted` 在满足交付完成（且若有 `prod` 变更则在其工单回执落盘后）入队正式版摘要与 RAG 索引任务；事后工单更新重新生成更高 `pub_version`。
2. **白名单内容渲染器与策略校验**：
   - 默认白名单模板仅输出：`title`、`requirement_id`、`revision`、`goal`、需求条目 ID/标题/摘要、验收结论汇总、PR 链接列表、生产工单链接列表；
   - 仅当目的地配置 `allow_full_td=True` 时才附加 `td_markdown`；仅当 `allow_external_change_details=True` 时才附加变更摘要；所有输出必经 `DEFAULT_REDACTOR.redact_text()`；
   - 发布前核对 `data_classification` 与 `destination_acl` 非空且匹配策略，不合规直接置为 `BLOCKED_POLICY`。
3. **执行器、领取租约与双载体调度**：
   - 投递前执行条件更新领取租约（`lease_owner = f"{hostname}:{pid}:{uuid}"`, `lease_expires_at = now + 90s`），崩溃后其他进程可安全接管过期租约；
   - 投递前检查是否存在同 `artifact_key` 且 `pub_version > self.pub_version` 的更高版本任务，有则直接标为 `SUPERSEDED` 跳过；
   - `af ui`：在 [server/app.py](../src/agentforge/server/app.py) 的 `_lifespan` 启动轻量后台异步轮询协程（扫描 `PENDING` 及到期 `FAILED` / 过期租约 `PUBLISHING`，指数退避最多 5 次）；
   - 纯 CLI：命令结束前调用 `await publisher.flush_for_requirement(req_id, timeout_sec=15.0)` 尽力投递，超时立即落盘保留 `PENDING` 并正常返回 0，用户可随时运行 `af requirement publish-retry <req-id>` 补跑。

### 6.7 统一环境漂移观测证据（`contracts/external.py`）

```python
class ExternalDriftEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource_id: str
    physical_target_key: str
    expected_version: str | None = None
    observed_version: str | None = None
    related_apply_id: str | None = None
    failed_check: str = ""
    observation_status: Literal["confirmed_drift", "unobserved_pending"]
    owner_hint: str = ""
    summary: str
```
- 仓内 `TriageResult`（[contracts/verify.py](../src/agentforge/contracts/verify.py)）与跨仓 `IntegrationTriagePayload`（[requirements/models.py](../src/agentforge/requirements/models.py)）均新增 `external_drift: list[ExternalDriftEvidence] = Field(default_factory=list)`；
- 当 `root_cause == ENVIRONMENT_FAILURE`（仓内）或 `classification == "environment"`（跨仓）且存在 `confirmed_drift` 观测证据时，流程确定性暂停并引导重验或进入授权变更门禁，阻断误派 `S3-Fix` 代码修改。

---

## 7. API、CLI 与 Web 控制台设计

### 7.1 REST API（`server/_external_routes.py`，受现有 Origin + `X-AF-Token` 守卫）

| 方法与路径 | 用途 |
| --- | --- |
| `GET /api/external/providers` | 查看组织级注册的只读 MCP Provider 上限列表（零明文凭证） |
| `GET/PUT /api/projects/{project_id}/external-resources` | 读写项目资源绑定、`prod_ticket_trigger`、发布策略与 `agent_env_allowlist` |
| `POST /api/projects/{project_id}/external-resources/{resource_id}/probe` | 触发一键连通性检测（`af_inspect` / `af_kb_search` 空探针） |
| `POST /api/requirements/{req_id}/clarifications/{cid}/confirm` | 人工拍板澄清项/信源冲突（写入 L1 `decision` + `decision_audit`） |
| `GET /api/runs/{run_id}/external-changes` | 查询单仓 `test` 预演 Diff、审批绑定摘要与执行/回滚回执 |
| `POST /api/runs/{run_id}/external-changes/approve` | 批准单仓 `test` 外部变更（请求体可选 `ephemeral_secrets`，内存直传不落日志） |
| `POST /api/runs/{run_id}/external-changes/reject` | 驳回并附意见触发 `S2-Rework` |
| `GET /api/requirements/{req_id}/prod-changes` | 查询 `prod` 提单资格检查结果、聚合 Diff 与工单列表 |
| `POST /api/requirements/{req_id}/prod-changes/plan` | 触发或刷新 `prod` 预演 |
| `POST /api/requirements/{req_id}/prod-changes/submit` | 审批并提交 `prod` 生产工单（可选 `ephemeral_secrets`） |
| `GET /api/requirements/{req_id}/publications` | 查询 Outbox 发布列表、预览白名单内容与直达链接 |
| `POST /api/requirements/{req_id}/publications/{pub_id}/retry` | 手动重试失败或过期租约的发布任务 |

### 7.2 CLI 扩展（`cli/external.py`）
- `af doctor --mcp-matrix`：运行三家 CLI + 本地受信 `stdio` Proxy + Mock 探针矩阵并输出结构化检查表；
- `af external diff <run-id>` / `af external approve <run-id>` / `af external reject <run-id> -m "..."`；
- `af requirement prod-status <req-id>` / `af requirement prod-submit <req-id>`；
- `af requirement publish-status <req-id>` / `af requirement publish-retry <req-id>`。

### 7.3 Web 控制台组件（`web/src/`，遵循 [DESIGN.md](../DESIGN.md)）
- `web/src/api/external.ts`：强类型 API 封装；
- `web/src/components/ExternalResourcesDrawer.tsx`：项目级资源绑定、发布授权与连通性探测抽屉；
- `web/src/requirements/ExternalReferencesCard.tsx`：需求分析区参考链接输入、`ExternalReference` 核验/漂移标记与 `source_conflict` 高亮拍板；
- `web/src/run/ExternalChangeApprovalCard.tsx`：挂载于 `GatePanel.tsx`，展示分组 Diff、风险等级、临时凭证输入与审批/驳回操作；
- `web/src/requirements/ProdTicketsPanel.tsx`：挂载于 `AcceptanceStageView.tsx`，展示提单资格核查与生产工单链接汇总；
- `web/src/requirements/PublicationStatusBar.tsx`：挂载于 `RequirementWorkspace.tsx` 顶部，展示 Wiki/RAG 同步状态、白名单预览与「重新同步」按钮。
- 完成后统一执行 `pnpm --dir web run build` 刷新 `src/agentforge/ui_dist/`。

---

## 8. 离线 Mock Server 与全量自动化测试矩阵

### 8.1 全品类无凭证本地 Mock MCP Server（`mcp_runtime/mock_server.py`）
以可配置内存/临时文件状态运行，完整实现全部标准契约，供非 `live` 测试与后续团队自研 Provider 参考：
- 支持模拟：`knowledge_base`（含 `published`/`draft`/`deprecated`、过期时间、ACL 拒绝）、`wiki`/`rag`/`git_docs`（含版本条件更新冲突、限流超时）、`database`/`config_center`/`iam`/`i18n`/`ticket_platform`（含静态红线、版本漂移、`af_apply` 崩溃注入、`af_get_apply_status` 精确状态矩阵、可逆与不可逆回滚、租约冲突）。

### 8.2 必过测试套件（`pytest -m "not live"`）

| 测试文件 | 核心验证不变量 |
| --- | --- |
| `tests/unit/test_architecture_guardrails.py` | 新顶层包 `mcp_runtime`、`external_gate` 依赖红线与全仓库单文件 `<= 500` 行守卫 |
| `tests/unit/test_external_config_security.py` | 废弃 `access` Fail-Fast、仓库扩权/改命令拦截、明文 URL/敏感键拦截、Agent 环境变量白名单不含任何外部写凭证、`session_fingerprint` 权限变化失效 |
| `tests/unit/test_mcp_proxy_and_lifecycle.py` | Proxy 物理屏蔽 `mutation`、参数/目标校验、次数限额、超时熔断、响应脱敏截断、KB `reference_only`/`staleness_warning` 包装；Windows/POSIX 正常退出、超时、取消、崩溃、持管道后代进程零残留 |
| `tests/unit/test_external_source_truth.py` | 模型自填 `Clarification.decision` 强制清零、人工拍板 `decision_audit` 冻结门禁、人贴链接精准 `af_kb_fetch` + 按需 `af_kb_search`、Stage 2 默认不挂知识库 |
| `tests/unit/test_external_manifest_and_gate.py` | Wave 分 Task 声明零冲突合并、规范化去重与同对象冲突阻断、离线检查 vs Apply 后环境验证解耦、审批绑定 HEAD/清单/远端版本防漂移、`S3-Fix`/救火/`reverify` 外部契约变动失效 |
| `tests/unit/test_external_reconcile_and_lease.py` | `APPLYING` 崩溃窗口经 `af_get_apply_status` 处理 `applied`/`not_found`/`partially_applied`/`unknown`、跨 `cycle` 补偿回滚与 `expected_current_version` 漂移拦截、共享 `test` 环境漂移使 E2E 快照失效 |
| `tests/unit/test_external_prod_and_publisher.py` | `standard`/`lite`/`verify` 与 `include_stage3=false` 模式矩阵、`on_pr_merged` vs `on_pr_opened` 资格校验（拦草稿 PR 与过期证据）、白名单摘要过滤与 ACL 阻断、`revise` v1 迟到重试转 `SUPERSEDED`、CLI 15s 超时落盘与 `publish-retry` 补跑 |
| `tests/integration/test_external_cli_adapters.py` | `claude-code` / `codex` / `agy` 参数构造（含空绑定、受控 Proxy、零明文凭证入命令行、企业配置冲突检测） |

---

## 9. 实施批次与合入顺序

1. **Batch 1（安全底座 + 上下文/信源裁决 + 产物回写全闭环）**：
   - 更新 `pyproject.toml` 与 `test_architecture_guardrails.py`；
   - 落地 `config/secrets.py`、`config/schema.py`、`config/loader.py`、`config/roles.py`、`contracts/external.py`、`mcp_runtime/*`（含全品类 `mock_server.py`）；
   - 升级三家 CLI 适配器与 `InvocationRunner` 环境变量白名单 + `af doctor --mcp-matrix`；
   - 落地 Stage 1 人贴链接/按需检索/防自批 L1 门禁、Hub `_external_store.py` + `_publisher.py` Outbox、对应 API/CLI/UI 与单测回归。
2. **Batch 2（外部变更全闭环 + 完整控制台 + 漂移归因与复盘）**：
   - 拆分 `stages/_stage2_gates.py`、`kernel/external_store.py`、`control/_external_actions.py`、`server/_external_routes.py`；
   - 落地 `external_gate/*`（Wave 归并、静态安检、`ExternalChangeGate`、异步对账与补偿、全路径契约守卫）；
   - 落地 Hub `_external_lease.py` + E2E 快照绑定 + `_external_prod.py`（双门槛资格校验与 `revise` 处置）；
   - 落地统一 `ExternalDriftEvidence` 归因、需求复盘采集、全量前端面板并执行 `pnpm --dir web run build`，通过 `ruff check`、架构守卫与全量 `pytest -m "not live"`。
