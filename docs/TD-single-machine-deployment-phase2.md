# AgentForge 单机部署阶段 2 · 产品需求与详细技术设计

- 文档状态：**待评审 / 待实施**（不代表已实现）
- 日期：2026-12-23
- 实施基线：main `43754e1`、[PR #10](https://github.com/lizejiong/AgentForge/pull/10)
- 优先级：P0（当前迭代）；后续专项顺序见 [ROADMAP.md](ROADMAP.md)

## 1. 背景、目标与范围

阶段 1 已完成 Compose 部署、凭证卷、安全路径约束、极简认证、bwrap 沙箱、并发档位、异步需求任务和重启自愈。现有部署仍需运维人员进入容器手动 `git clone`；项目只记录本地仓库路径，建需求前无统一远端同步流程；需求交付直接调用 `gh`；托管 E2E 使用固定配置端口，冲突时报错；磁盘治理缺乏全局预览与保护机制；状态通知依赖页面观察。

本期目标：在既有单机、可信小团队边界内，从 Web/CLI 完成远端仓库接入、分支同步、需求派发、验证及交付，并能长期稳定运维。无须为了每个需求进入容器执行 Git 或清理磁盘。任何基础设施失败均不得伪装成业务验证成功。

| ID | 功能 | 首版范围 |
| --- | --- | --- |
| DEP2-01 | 托管仓库 | HTTPS / SSH Git URL、克隆、状态、重试、手动 Fetch；保留已有本地路径接入 |
| DEP2-02 | 基准同步与冻结 | 托管仓库建需求前自动 Fetch、远端分支选择、冻结具体提交、可复验 |
| DEP2-03 | VCS 解耦 | Git transport 与平台 PR provider 分离；GitHub 实现，其他 Git 服务器可 clone/fetch，未实现 PR 能力时明确提示 |
| DEP2-04 | 托管 E2E 动态端口 | 可配置端口池、跨进程租约、明确注入启动参数、进程与就绪身份校验 |
| DEP2-05 | 存储与 GC | 容量概览、低磁盘写入准入、清理预览/执行、自动清理安全缓存、证据保留 |
| DEP2-06 | Webhook 通知 | 受控出站通知、持久化 Outbox、失败重试与审计 |
| DEP2-07 | 兼容和部署验收 | 本地 / Docker / Windows，旧 SQLite 自动迁移，文档、端到端回归 |

**非目标**：不做 Stage 3 质量引擎重构或真实业务评测体系（两者已列为下一轮 P0）；不修改现有 AC/E2E 强制门禁和生产提单资格语义；不引入多租户、跨机 Worker、远程队列、PostgreSQL、GitLab MR 实现、入站 Issue Webhook、MicroVM、离线制品分发。继续使用单机 SQLite、系统文件锁、现有进程管理和资源限制器。

## 2. 架构与复用边界

现有文件与下一步职责：

| 现状 | 改造 |
| --- | --- |
| `requirements/models.py` Repository 仅含本地 path、base_ref；`_catalog.py` 保存项目并在 create 解析提交 | 新增受管仓元数据、托管仓服务；local 路径保持兼容；冻结行为仍由需求层负责 |
| `kernel/git_manager.py` Git/Worktree/提交操作 | 保持现有公共内核接口，另建小模块负责受控远端传输；不得把平台 API 或业务流程塞入 GitManager |
| `requirements/_repo_delivery.py` 直接 push + gh；`_external_prod.py` 直接读取 PR 状态 | 抽出平台 provider，统一界面、远端回执和失败码，调用现有资格判断 |
| `server/jobs.py` 内存需求任务、`recovery.py`、`kernel/file_lock.py` | 复用异步任务/event/SSE、锁与恢复原语，远端有副作用操作额外持久化操作意图与结果 |
| `e2e/_runner_env.py` 启动 dev server 和固定端口探针；`e2e/_runner_helpers.py` 恢复及目录清理 | 新端口租约与身份检查；替换未经保护的滚动清理逻辑为共享 GC 策略 |
| `requirements/store.py` Hub SQLite、单仓 state DB | Hub 中新增幂等迁移表，不重置旧 Run / review / E2E 数据 |
| `requirements/_publisher.py` 受控发布 Outbox | 通知复用其持久化派发设计与生命周期，不复用外部变更资格或混用发布状态 |
| `server/runtime.py`、`server/auth.py`、`DESIGN.md` | 保持路径、CSRF、Origin、审计，以及可信小团队的访问模型；新页面遵循现有设计 |

建议新增模块（名称可在实施前确认）：`kernel/remote_git.py`、`kernel/port_lease.py`、`kernel/storage_gc.py`、`requirements/_managed_repos.py`、`requirements/_vcs.py`、`requirements/_storage.py`、`requirements/_notifications.py`、`server/_deployment_routes.py`，按实际职责进一步拆分；前端抽取项目仓库管理、运行资源及通知组件。业务服务可依赖 kernel，kernel 不得反向依赖 requirements/server；不扩大架构守卫例外。新增生产 Python 模块 ≤500 行。

## 3. DEP2-01/02：仓库托管、同步与规格冻结

### 3.1 数据与路径

保留 `Repository.path`、`base_ref`、`repo_id`，新增兼容默认 `source_mode: local | managed = local`、`managed_repo_id`（仅 managed），不把含凭证 URL 写入项目/需求记录。独立表 `managed_repositories`：

| 字段 | 约束 |
| --- | --- |
| managed_repo_id | 内核分配不可变 ID，主键 |
| project_id, repo_id | 唯一逻辑绑定 |
| canonical_remote, vcs_provider | 非秘密规范化 remote；git + 可选 github |
| checkout_relpath | 由内核生成，不接受客户端路径；相对受管根 |
| default_remote_branch | 分支短名，不接受命令选项或任意 refspec |
| status | provisioning / ready / error / repair_required |
| last_fetch_at, last_fetch_result, error_code | 最近同步时间、结果与脱敏原因 |
| created_at, created_by | 审计字段 |

默认受管根 `$AGENTFORGE_REPO_ROOT/managed/<project-id>/<managed-repo-id>/`（Compose 已配置对应 repos 数据卷）。限制在既有 allowed_repo_roots 内，校验解析后的路径、父目录及实际文件类型；拒绝软链/重解析点越界、共享路径和非预期目录。远端标识和路径不可在历史需求仍引用时替换；更换远端必须创建新托管仓，不覆盖旧目录。local 模式不迁移、不自动 Fetch、不自动删除用户自管仓。

### 3.2 接入与同步请求安全

管理员/受信运维者通过环境或组织配置设置 Git remote 允许的 scheme / host / 可选端口；server 的 Web remote 接入默认需要显式允许域名（可配置企业内网 Git 主机），拒绝未知 host、`file:`、本地路径、`ext::`、自定义远端 helper、嵌入用户密码/Token、query/fragment、参数注入及未经授权的跳转。允许 HTTPS 与明示 SSH（限制 SSH user、host/port，保持 host key 验证），拒绝命令执行型 Git/SSH override。不从仓库内容读取凭证配置或自动启用子模块、LFS smudge、hook；如确有业务需要另行受控开通。

使用参数数组、固定协议/transport 配置、禁止交互提示、有限超时与受控环境：仅把 Git 所需的受信凭证助手、SSH agent/known_hosts、可信 CA 配置提供给 transport；禁止传入其他模型、E2E、MCP 和发布机密。凭证通过部署端凭证卷/受信助手预设，不在浏览器表单、argv、DB、事件、PR 正文或日志里传输。受管服务用网络策略限制到配置的 Git 服务；HTTPS 不跟随未经再授权的跳转，SSH 禁止未受信代理、交互及未知 host key。所有 stdout/stderr 在出日志与 API 前脱敏并截断。

### 3.3 克隆和 Fetch 状态机

1. 请求显式选择项目、repo_id、remote、默认分支；后端校验权限与允许列表，并在 SQLite 中持久化 `repo_operations` 意图（op_id、type、repository、request_key、actor、status、created_at 等）。
2. 获取以规范仓库 ID/路径为 key 的跨进程锁；同一逻辑仓同一时刻仅一个 clone/fetch/push 操作。重复相同请求返回原操作；不同参数重入报冲突。不持 SQLite 写事务执行外部命令。
3. Clone 使用受管根下同一文件系统的临时目录（由 op_id 派生）；验证非空 Git 仓、origin 身份和所选 ref 存在后原子 rename 到正式目录、关联项目。只注册 ready 仓；已存在目录不得覆盖。
4. 失败：保留脱敏错误和可重试状态；仅清理本 op 拥有并确认无进程的临时目录。崩溃后持锁检查 journal、目标目录、remote 与 ref，一致即补登记，否则 repair_required；禁止盲目重克隆。
5. Fetch 仅更新受管远端跟踪引用，使用显式受限分支 refspec；不执行 pull、reset、checkout、merge 或自动 prune 可达历史引用。不得修改用户原分支、工作树或已有交付分支。分支列表显示上次成功同步时间以及当前同步状态。
6. 远端认证失败、离线或 ref 不存在明确阻断 live-sync 建档。可在 UI 明示选择「使用已缓存提交」且展示缓存 SHA 与时间（审计 actor/reason），不静默使用旧版本。默认严格新鲜 Fetch。

跨进程锁在持有期间可同时使用 Git 原生引用锁；不要在等待全局资源槽时持有另一个 worker 需要的 Run 锁。长操作异步、可取消并记录终止结果；服务重启将无持锁者运行操作标记 interrupted，先对账后允许重试。HTTP 请求断开不等同于任务取消。

### 3.4 创建需求的 commit 冻结

- 托管仓在需求创建前按稳定 ID 顺序完成选中仓的同步，成功后将选择的短分支解析为明确的 `refs/remotes/origin/<branch>^{commit}` 或用户显式选中的缓存提交；基准短分支与最终 delivery target 分开存储，不能将 `origin/main` 误作 PR 目标。
- `verify` 模式仍分别冻结 base/target，保留现有显式目标语义；不把远端 HEAD 漂移误当成已冻结目标。禁止未经授权的 arbitrary revision expression，保存候选仓 remote 身份、路径、base_ref、base_commit_sha、target_commit_sha、fetch 版本信息。
- 多仓全部成功后原子创建需求记录；失败不生成部分需求或偷偷使用旧 commit。被冻结的 SHA 用受控私有 `refs/agentforge/pins/<requirement-id>/...` 或等效长期引用保活，防远端强推和后续 Git GC 破坏历史可复验性。写入 journal，崩溃清理未关联 pin 需同时核对 Hub 实际需求。
- 重复 Fetch 或远端更新不改变已有需求、Run、评测及 E2E 快照。创建新修订/新需求明确重新选择同步基线；不在 resume/reverify 时自动换基线。
- 本地接入与项目 YAML 仍按已有路径解析，无远端连接要求；未登记/未 ready 仓不能派发。

## 4. DEP2-03：VCS Provider 与交付

### 4.1 接口分离

`RemoteGitTransport` 提供 clone、fetch、list remote-tracking branches、resolve commit、push verified ref 与远端信息查询；不包含 Web/业务状态。参数受控，所有调用共享超时、脱敏、命令环境及错误类型。

`VcsProvider` 接受已核验的 remote identity 与交付参数；提供 capability（create_pr / get_pr / find_pr 等）、`create_or_find_pr`、`get_pr`。当前 GitHub 使用受信 gh CLI（显式 repo 与服务主机、预配置认证卷），禁止任意命令拼接；其他远端仅 Git transport，可显示手动交付指引，不假装支持 MR。避免把 GitHub 专用逻辑放进 Kernel 或硬编码在 requirement 控制器。

`PRReceipt` 记录 provider、remote、pr_id/url、state、draft、base_ref、head_ref、head_sha、merge_commit_sha（可空）；业务侧将 receipt 与 requirement/repo/run/verified_commit_sha 绑定。Provider 返回独立失败码：AUTH_REQUIRED / NOT_SUPPORTED / REMOTE_MISMATCH / STALE_HEAD / REMOTE_ERROR 等。

### 4.2 强绑定及幂等交付

- 保留仓内有效验收以及需求级 E2E、外部漂移等现行资格检查；不允许 transport/provider 代替验收判定。对外 push 前再次校验本地受验 commit、当前集成 branch head、只允许的报告归档链和冻结 remote；任何代码漂移阻断交付。
- 当前 `RepositoryDelivery.commit_sha` 表示 verified SHA；分支 head 可能包含合法 report-archive commit。新增独立 `head_commit_sha` 记录实际远端 PR head，并保留 verified SHA。不得把实际 head 硬写成 verified SHA 或因报告归档错误地拒绝合法交付。生产提单仍检查需求已验收、verified SHA 一致、真实远端 PR target/head/draft/state 以及 TEST 环境漂移；旧记录缺少 head SHA 则重新读取验证，不能猜测。
- 推送前 journal 记录 source/head/target/verified SHA、remote 和 operation ID；禁止默认 force push。创建 PR 前按 remote+head+target 查询已有 PR，仅复用属于本次交付且身份完全一致的 PR。网络超时先对账（查询远端 ref/PR）再重试，避免重复 PR 或错误覆盖。远端无法确认进入 reconcile_required，界面展示待对账，不能记作成功。
- PR 正文沿用需求、仓内 AC、验证摘要，仅使用脱敏受控内容；草稿与正式 PR 状态清晰分开；无自动合并。local merge 保留现有手动操作契约；托管仓默认推荐 PR 而非直接改基准分支。
- 新 provider 同时被 `_repo_delivery.py` 与 `_external_prod.py` 使用；现有 AgentForge 自身复盘 PR 可在不改变权限与基线的情况下复用 transport 层，非本期必须迁移项。

## 5. DEP2-04：E2E 动态端口和本地服务身份

### 5.1 配置与兼容

保留 `frontend_service_mode=external|managed` 以及当前 fixed port 行为。新增 `managed_port_mode: fixed | auto = fixed`（旧配置默认 fixed）；server 新建托管前端默认推荐 auto，external 不分配端口。部署级端口池示例 `AGENTFORGE_E2E_PORT_RANGE=18000-18999`，必须校验范围、排除 AgentForge UI/保留端口。默认仅绑定 127.0.0.1，不对外发布业务 dev-server 端口或做自动反代。

动态模式采用明确契约：仅允许 `dev_server_command`、`dev_server_env`、`base_url`、`dev_server_ready_url` 及确需指向本次前端的 `login_url` 对固定标记 `{AF_E2E_PORT}` / `{AF_E2E_HOST}` 作字面量替换，注入 `AF_E2E_PORT` / `AF_E2E_HOST`；环境合成在运行前复制配置，不持久化实际端口为项目默认。不做 shell 解释、不替换任意 env key、不自动猜测 npm/Vite/Next 启动参数，应用必须显式按契约监听端口。例如：

~~~yaml
frontend_service_mode: managed
managed_port_mode: auto
dev_server_command: ["npm", "run", "dev", "--", "--host", "{AF_E2E_HOST}", "--port", "{AF_E2E_PORT}", "--strictPort"]
base_url: "http://{AF_E2E_HOST}:{AF_E2E_PORT}"
dev_server_ready_url: "http://{AF_E2E_HOST}:{AF_E2E_PORT}/"
~~~

示例为支持相应参数的 Vite 项目；其他框架按其命令适配。托管模式校验最终 URL host/port 与租约一致；外部后端 URL 与 E2E 凭证不改变。正式验收仍需要环境确认和冻结快照，实际 host/port、PID 与本次 execution identity 作为运行证据写入，分配的临时端口不是业务规格版本。

### 5.2 租约与竞态

- E2E 现有 run lease + 全局 E2E 槽之内分配端口，先选池中可用端口、取得以端口与运行域为 key 的跨进程文件锁、持久化 lease（run_id、port、runtime_id、pid/start_identity、state、timestamps）。检查已绑定端口且不复用陌生服务。
- 文件锁只防 AgentForge 自己的竞争；OS 进程可能在探测后抢占端口。必须要求服务严格绑定（不自动跳到下一端口）、启动后验证自身进程/子进程实际持有监听 socket，并检查精确已租 URL 的就绪探针。Linux / Windows 使用可证明的进程组/Job Object + socket owner 证据；不能证明属于本次进程则明确失败，不因 URL 返回 200 就准出。允许有限次数换端口重试，先确认旧进程已清理；不终止陌生进程。
- 从启动到执行期间持续关联租约，运行完成、失败、取消或超时后先终止本运行的进程树，再核实端口已释放并清理 lease；若无法确认，进入 cleanup_pending 且端口不归还池。重启 recovery 依据 runtime_id + pid/start_identity + 文件锁持有状态对账，禁止杀死 PID 复用的其他进程。
- 当前 API-only/external 模式不改变网络策略。动态模式没有浏览器也可执行，Runner 的 report identity/snapshot/required-case 完整性规则不降级。
- 资源耗尽时给出端口池占用/等待提示，不抢占活跃租约。整个端口池对 AgentForge UI、其他项目及进程隔离透明；多实例共享同一个 Hub 不是本期支持场景。

## 6. DEP2-05：磁盘容量、GC 中心和可追溯性

### 6.1 观测与准入

磁盘状态按文件系统/数据根聚合而非简单相加；按受管 repo、Worktree、E2E 产物、缓存、脱敏日志、Hub DB 分类估算已用容量（不跟随 symlink，处理 hardlink/跨设备及无法读取情况），展示测量时间、可用容量、是否正在运行。扫描在后台并有限速/超时；`/api/healthz` 继续轻量，不进行全盘扫描。

组织级可配置 warning/critical 空闲字节与百分比阈值（默认建议 warning=max(5 GiB,10%)、critical=max(2 GiB,5%)，实际写入前检查最紧张的目标文件系统）。达到 critical 拒绝新 clone / 新 requirement 写入型派发 / E2E 安装/产物等高写入任务，允许状态查询、取消、恢复必要的元数据收尾及合规清理；不要停止健康运行的任务或宣称硬盘恢复。状态必须区分空间不足、配置不足、扫描失败。

### 6.2 可删除边界

| 类别 | 自动清理 | 保护规则 |
| --- | --- | --- |
| 已中断且确认无主的临时克隆、导出/cache 临时目录 | 可以，达到保留期 | journal + 路径校验 + 进程身份 + 文件锁，未对账不得删 |
| 可重建依赖缓存、旧诊断 E2E 大附件 | 可以，按 TTL / quota | 非运行中、无当前证据引用、留最小诊断摘要 |
| 过期正式验收附件 | 不默认自动删 | 明确人工确认，但当前/有效/被复盘或发布引用证据始终保护 |
| Worktree/branch | 仅复用现有安全清理入口 | 活跃/暂停/人工改动/待复验/冲突/可恢复一律保护；不 raw rm 工作树，不强制删分支 |
| 需求原始资料、规格、冻结/受验 commit 及 pin、Hub/Run/review DB、配置/凭证、正式最小证据 | 不删除 | 不提供一键清除，永久受保护或需另行归档协议 |
| 外部注册本地 repo | 不删除 | 不管理用户仓磁盘生命周期 |

扩大 GC 前先替换现有 E2E `cleanup_e2e_artifacts` 只按序号和 pid 文件的滚动清理方式：保护最新正式验收、有效 waiver/反馈/发布/复盘所引用的证据与所有非终态运行。失败/过期不等于可删除；元数据必须保留，附件被删后有 tombstone/清理回执，下载返回明确已过期（410 或一致的状态），不能把缺失证据误标有效。对正式验收最小报告保持完整，任何可选大附件清理不改验收结论；若无法保证有效性则不删除。

### 6.3 预览、执行与审计

- `GcPlan` 包含 plan_id、generated_at/expires、候选对象 ID、类型、估计 bytes、所有者状态、path fingerprint、保护原因和计划 digest；UI 展示删除项、保护项与预计释放空间。默认 dry-run。
- 执行只接受 plan_id + digest + 用户确认，不接收任意路径。取得类别对应 lease/Run lock，逐项重新检查引用、进程、安全路径、文件身份与保留策略；计划变更/过期要求重新预览，不能「按旧列表硬删」。使用不可跟随链接的安全删除原语，失败逐项记账，不删除父根或 DB。
- 持久化 `gc_actions` 回执（plan/action/object、actor、before/after、actual_bytes、outcome、reason），记录跳过/失败；异步执行可重试、可崩溃对账，未知状态不扩大删除范围。仅自动执行预先配置且非证据型的安全策略，受保留期限制。
- 首版不自动运行 `git gc --prune=now`、不回收 pin、不删除仓库、不清理 Docker 卷；避免影响可复验提交。空间预警可以通过下节通知机制发出。

## 7. DEP2-06：出站 Webhook 通知

### 7.1 事件与配置

最小事件集：`requirement.accepted`、`requirement.blocked`、`run.completed`（独立 Run，可单独启用）、`run.escalated`、`e2e.failed`、`repo.operation_failed`、`delivery.pr_created`、`storage.warning`。同一 requirement 状态与快照/版本未变化时不因轮询重复通知；多仓进度变化不伪装成需求已验收。

组织级配置命名目标（ID、明确 allowed destination、订阅 event types、enable、secret env reference），项目仅绑定已有目标 ID；需求/Agent 无权添加 URL 或修改签名密钥。默认关闭。目标为经运维者配置的固定 HTTP(S) endpoint（默认 HTTPS，内网 HTTP 需显式开启）；禁止请求体/需求文档驱动 URL、凭证 URI、任意 header、未经授权跳转、代理泄露或访问 metadata/loopback 等不允许地址。限制 host/port 和实际解析地址、连接使用校验后的目标并保持 TLS host 验证，防 DNS 重绑定；内网允许明确网络范围，仍 fail-closed。部署网络出口策略作外层保护。

签名密钥和认证信息只从部署端 Secret 环境引用读取，不进入事件、配置历史或产物。通用 JSON webhook，附事件 ID、时间、HMAC-SHA256 版本签名；不直接实现所有 IM 厂商自定义格式，后续如需通过适配器或企业中转实现。

### 7.2 持久化与交付语义

Hub 新增 `notification_outbox`（event_id、destination_id、event_type、subject_id、subject_version、payload_json、status、attempts、next_retry_at、lease_until、last_error、delivered_at），唯一键 (event_id,destination_id)。持久化业务事实时通过同事务 outbox 或可重放的确定性事件扫描入队；独立 Run 的仓库 DB 事件使用持久化 checkpoint + 去重入队，进程崩溃不能遗漏事实，也不能重复生成新 ID。通知 worker 单机启动、有限并发、可恢复租约；不在 Run 锁和业务 DB 写事务内发送 HTTP。

请求 timeout/限长/脱敏；2xx 成功，429/5xx 和临时网络故障指数退避加抖动（有限次数），4xx 配置/权限错误进入 failed 等人工重试；重启对账超时 lease。HTTP 响应丢失可能重复发送，明确 at-least-once，不宣称 exactly-once；同 event_id 用于接收方幂等。通知失败独立显示，不改变验收结论、不阻断需求交付。

载荷白名单：事件 ID、类型、发生时间、需求/Run/repo 逻辑标识、需求版本、状态、有限脱敏原因、受验 SHA、已知且合规的 PR URL、基于受信 public URL 生成的控制台链接。禁止源码、原始规格、日志全文、截图、凭据、环境变量与绝对本机路径。不在通知内提供 mutation 操作或无鉴权内部资源访问。

## 8. 数据库、API、CLI 与 Web 交互

### 8.1 存储和恢复

在现有 Hub 初始化中以 `CREATE TABLE IF NOT EXISTS` / 明确 schema version 等幂等迁移新增 managed_repositories、repo_operations、port_leases、gc_actions、notification_outbox（以及必要事件 checkpoint）；SQLite WAL/事务规范沿用 store。并发语义依靠 DB 唯一键和跨进程文件锁，不使用内存状态冒充持久化。已有项目 default local、已有 E2E 默认 fixed、已有通知默认 off、旧交付元数据保持可读。缺少新字段不回填错误事实；上线前备份并验证旧库升级与重复启动。

### 8.2 接口草案

以下命名为建议契约，开发前与现有 router 命名对齐；所有写接口继续 Origin + CSRF / Bearer 守卫，actor 取服务侧认证，不信任客户端传入 actor。查询返回逻辑 ID、脱敏信息、状态及可恢复指引；避免扩大本机路径披露。耗时请求返回 202 + operation ID，可查询/取消；冲突 409，参数 422，低存储 507 或统一业务错误码。

| 入口 | 能力 |
| --- | --- |
| POST /api/projects/{project_id}/managed-repositories | 登记远端、异步 clone |
| POST /api/projects/{project_id}/managed-repositories/{repo_id}/fetch | 刷新远端跟踪 refs |
| GET /api/projects/{project_id}/managed-repositories/{repo_id}/branches | 分支与 SHA、同步元数据 |
| GET /api/deployment/operations/{op_id}；POST .../cancel | 操作状态、进度、取消 |
| POST /api/requirements | 托管仓前置同步 + 冻结；兼容旧 local 请求；可通过新异步入口避免长请求 |
| GET /api/deployment/storage | 容量、阈值、统计状态 |
| POST /api/deployment/storage/gc/preview；POST .../execute | 计划、摘要绑定、清理回执 |
| GET /api/deployment/notifications；POST .../{id}/retry | 发送状态、失败后受控重试 |

CLI 候选：`af requirement repo clone/fetch/branches`、`af deployment storage status/gc --dry-run`、`af deployment notification status/retry`。Web 与 CLI 调用同一 service，不能绕过当前锁、URL 策略、审计和清理检查。现有 `af requirement project` YAML、`af ui`、`af e2e` 参数保持兼容。

### 8.3 Web 交互

- 项目仓库管理提供「本地路径 / 远程托管」选择，远程输入只需要 Git 地址、名称和基准分支（认证由部署端配置），显示克隆进度、仓库状态、最近同步、刷新和失败重试；不展示 secret、不要求填写服务器绝对路径。
- 新建需求显示选择分支和即将冻结的 SHA；托管仓同步时显示进度与失败原因，明确新鲜/缓存选择；已建档只展示冻结 SHA，Fetch 不改变既有需求。
- 交付区显示 VCS 类型、支持能力、PR 回执与对账状态；不支持 PR 时提示手工流程。
- E2E 环境设置在现有抽屉增加固定/自动端口选择和契约示例；结果展示实际端口及失败诊断，不把 ephemeral URL 保存为默认值。
- 单机运维入口聚合资源槽、磁盘、GC 预览与清理历史、通知状态，不新增复杂角色后台。危险操作明确二次确认，长操作可离开页面并重新进入恢复观察。遵循 [DESIGN.md](../DESIGN.md)，刷新构建产物，不手改 ui_dist。

## 9. 实施批次与依赖

各批次均在独立可 review 的提交/PR 内完成，保持现有主分支行为，允许暂停。每批发布必要的 README/.env 示例与对应测试，不将未实现 API 描述成可用。

| 批次 | 需求 | 实现及退出条件 |
| --- | --- | --- |
| 2A 托管仓底座 | DEP2-01/02 | 安全 remote transport、仓库登记/journal、克隆/Fetch/refs、建档冻结与 pin、CLI/API/项目 UI；仓库重启/离线/并发/缓存策略测试 |
| 2B VCS 交付 | DEP2-03 | provider capability、GitHub 适配、远端 head vs verified SHA 双绑定、幂等 PR、生产资格复用；其他远端清晰降级 |
| 2C E2E 端口 | DEP2-04 | 跨进程端口租约、命令注入、严格身份/释放/恢复、Web 配置、实际 managed dev-server 验收；兼容 fixed/external |
| 2D 存储治理 | DEP2-05 | 容量扫描、准入、GC + 证据保护、回执、运维 UI/CLI；替代旧滚动清理并回归过期/有效附件 |
| 2E 通知 | DEP2-06 | 出站白名单、outbox、签名、重试/租约、事件可靠衔接、状态页面；模拟接收器实测 |
| 2F 综合验收 | DEP2-07 | 旧库迁移、README/.env、Web 构建、真实 Git、Windows 普通账号、Docker Compose 实跑及重启验证 |

2A 必须先完成；2B 依赖 2A；2C 可在冻结接口稳定后推进；2D 需要兼容 2A/2C 的对象生命周期；2E 使用前述操作事实；2F 覆盖全部。不要在 2A 同时塞入 Stage 3 重构。

## 10. 测试矩阵与正式验收

| 验收项 | 证据要求 |
| --- | --- |
| AC-DEP2-01 远端接入 | 真实临时 Git remote 或 CI 本地受控 HTTP/SSH Git 服务，Web/CLI clone/fetch 成功，路径/协议/URL/凭证注入拒绝；禁止引用真实秘密 |
| AC-DEP2-02 基线冻结 | 两次 Fetch 与远端强推后既有需求/Run/E2E SHA 不变，pin 保活；多仓一项同步失败无部分需求；缓存显式确认 |
| AC-DEP2-03 崩溃对账 | clone rename 前后、push 和 create-pr 回执前后中断再恢复、重复请求无重复目录/PR；真实 Git + fixture/受控 gh 替身 |
| AC-DEP2-04 VCS 资格 | GitHub provider 成功/失败、非 GitHub 无 PR capability；PR 实际 head 含合法归档且 verified SHA 一致；代码变化/远端不符/草稿/旧快照不得生产提单 |
| AC-DEP2-05 并发端口 | 两个有独立 worktree 的 managed 服务获得不同端口；外部抢占、服务自动跳端口、PID 复用、假 ready、取消和重启均不误用/误杀；使用真实服务，不只 mock 端口 |
| AC-DEP2-06 GC | 临时对象清理前后容量实测；活跃、暂停、脏 Worktree、有效正式证据、pin、外部本地仓均不被删；symlink/路径穿越/过期计划/竞态拒绝；低磁盘准入正确 |
| AC-DEP2-07 Webhook | 真实本地允许列表接收器校验签名、事件去重，429/5xx/断网重试、重启恢复、恶意 URL 不发送、失败不改业务结论 |
| AC-DEP2-08 回归与兼容 | 老 SQLite/配置升级前后项目、Run、E2E、review、prod 记录可用；现有 local/fixed/external 不变；环境无外部凭证仍能非 live 测试 |
| AC-DEP2-09 平台演练 | Compose 中通过 Web 接入真实 Git fixture、同步并冻结需求、测试/验收/模拟 PR、通知、GC、容器重建；验证数据、租约与恢复；Windows 普通账号执行适用的平台回归 |

批次自测以 `ruff check src tests`、`pytest tests/unit/test_architecture_guardrails.py -q`、`pytest -m "not live" -q`、`pnpm --dir web run build`、Runner 测试和现有平台 workflow 为基线，新增单元/集成测试覆盖表中场景，生成物由 build 刷新。使用受控 fixture/替身和真实 Git、实际进程/HTTP 测试，明确区分真实外部 provider 与模拟回执。未经授权不运行付费 CLI live 测试，GitHub 实仓 PR/真实企业 Provider 接入试点需用户另行授权，不能用 mock 假称已验证真实平台。

## 11. 评审决策、上线与回退

拟定默认决策（尚待评审确认）：
- 现有共享凭证卷作为可信单机的 Git 认证来源，不增加 Web 密钥管理器；server 远端地址默认需显式允许域名。
- GitHub 是首个 PR provider，GitLab/Gitea 等支持通用 Git 接入但 MR/PR 先不实现。
- 托管创建需求默认自动 Fetch 且失败阻断，明确提供缓存 SHA 选择；保留历史 local 完全兼容。
- 动态端口 opt-in（旧 fixed）；不做自动外网端口暴露。GC 默认 dry-run，仅安全缓存/临时物按显式策略自动清理。
- 通知为出站通用签名 JSON Webhook，默认关闭，不引入入站触发或 IM 专用 API。
- 实施过程中保持证据、外部状态及现有审批统一门禁；本期不改变 Stage 3 的执行策略。

发布前备份 `/data/agentforge` 的 Hub/仓库/必要配置及版本（不明文导出凭证），验证恢复；阶段 2 子功能通过组织配置逐项开启，发生异常时关闭自动 Fetch/端口/GC/通知等新行为，恢复到旧 fixed/local 入口。数据迁移原则是只追加、可兼容读取；降级旧版本前停止新 worker、释放租约、导出/保留新元数据，按备份演练确认，不直接回退 SQLite 或删除托管仓。部署文档需说明升级前置条件、最小权限、备份、排障和新旧配置差异。

**出期标准**：2A–2F 的对应验收项有可核验的实跑证据，主分支 CI 与 Windows/Docker 平台验收通过；未配置外部认证的功能明确标记待试点，不阻断离线回归。随后开始路线图中两个 P0 质量专项，先建立真实业务基线再推进 Stage 3。
