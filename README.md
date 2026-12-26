# AgentForge

**开源的、协议驱动的 AI 原生软件工程平台**

AgentForge 不自研 LLM 对话循环，也不自研 Coding Agent。它采用 **「外部 Coding Agent（Claude Code / Codex / Antigravity CLI `agy`）+ 确定性工程内核（AgentForge Kernel）」** 的二元极简架构，把需求转化为经过门禁验证、实跑测试取证、全链路可追溯的交付分支。

- 详细需求规范：[docs/PRD.md](./docs/PRD.md)（`v1.2.4` 基线）
- 详细技术设计：[docs/TD.md](./docs/TD.md)（`v1.1.2` 基线）
- 角色与治理设计：[docs/TD-roles.md](./docs/TD-roles.md)
- 近期开发顺序：[docs/ROADMAP.md](./docs/ROADMAP.md) · 当前专项：[单机部署阶段 2 详细设计与验收条件](./docs/TD-single-machine-deployment-phase2.md)
- 工程协作与架构规范：[AGENTS.md](./AGENTS.md) · 前端视觉规范：[DESIGN.md](./DESIGN.md)

---

## 首批运行环境

团队优先使用 Windows 11 普通账号和 Docker Linux amd64。原生运行需要 Python 3.12、Git 和用户可写的本地短路径。Runner 需要 Node.js 22.19+。仓库命令使用 YAML 参数数组，Web 前端启动项使用 JSON 参数数组。

## 核心特性

1. **统一需求交付中心（单仓 / 多仓一体）与三种交付模式**：
   - 统一通过 `af ui` 本地控制台或 `af requirement` 命令发起需求，支持多模态输入（Markdown、Word、PDF、Schema/Proto/SQL 与截图）并自动整理为企业标准 PRD / 可选 TD；
   - 支持 **`standard`**（需求分析与规格冻结 → Stage 2 隔离实现 → Stage 3 质量验证）、**`lite`**（快车模式，轻量规划 → 编码 → 验证）与 **`verify`**（仅对指定分支独立审查、补测与实跑验证）；
   - 多仓需求支持按跨仓依赖拓扑顺序派发各仓子 Run，并在验收阶段统一执行跨仓联调取证与单仓 Merge / 创建 PR。
2. **全程不碰用户原分支**：所有改动都在专属集成分支 `af/<run-slug>` 与临时 Worktree 中完成；只读步骤使用无软链临时 detached Worktree，并在结束时执行双层事后核对。
3. **波内先完先合 + 崩溃幂等恢复**：
   - 同波次任务并行编码，单任务自检通过立即串行 Squash 合入集成分支；任一任务失败则保留同波已合入成果，阻断下一波与准出。
   - 基于跨平台系统文件锁防止双执行器并发写；按暂停原因分流的 `Reconciler` 保护审批草稿、未提交人工修改与冲突任务 Worktree；人工救火提交记为 `PENDING_REVERIFY` 强制复验原失败检查；崩溃窗口按 `run_id + pending_merge_id` 精确幂等对账。
4. **实证准出与防假阳性门禁**：
   - Plan Gate（拓扑判环 + 波次计算 + 必选 AC 覆盖 + 同波文件重叠检测）、Scope Guard、测试改动安检（兼容同目录测试如 `*_test.go`）、测试防退化（仅扫描测试文件 Diff）、Diff 新增行密钥扫描与全链路日志脱敏。
   - 分层测试证据采集（显式配置 / `pytest` JUnit / `go test -json` / `vitest` / `jest` / `raw_output`）；当缺少结构化用例证据时确定性判定对应 AC 为 `Unverifiable` 并给出补配指引。
5. **CLI + 单机本地 Web 控制台（`af ui`）互通**：
   - 前端静态产物直接内嵌进 Python wheel，终端用户免装 Node.js；仅监听 `127.0.0.1`，带 `Origin` + `X-AF-Token` 防 CSRF；通过脱敏 `events.jsonl(seq)` 实现 CLI 与 Web 实时事件 100% 互通。

---


## 需求复盘

需求下的所有已启动仓库运行均停止后，可在 Web 需求详情页顶部的 **评测本次需求** 提示栏或「需求复盘」区域发起一次需求级复盘（不再为需求下的单个 Run 单独发起复盘；不属于任何需求的独立 Run 仍可在运行详情页发起单 Run 复盘）。

- **统一采集与一次诊断**：确定性采集需求 PRD、交付计划、澄清记录、跨仓依赖与联调证据，以及各仓库的运行轨迹与产物（未启动的仓库记录为未启动），再由组织级审计角色执行器做一次统一诊断，输出整体结论、汇总指标、每仓一句话结论、跨仓问题和去重消解冲突后的建议。若当前需求由上一版本修订而来，评测会自动带上上一版本的复盘摘要与建议落地状态以供对照。
- **按作用域分组落地**：
  - **配置建议**按作用域分为「需求流程（`roles.analyst.rules`，需求分析阶段会自动读取并冻结）」「共享默认（多仓共性问题，仅发布为共享默认并提示需同步的覆盖项目）」和「单仓配置（仅发布至对应仓库项目）」。版本记录支持查看和恢复，旧运行与旧分析保留各自使用的配置快照。
  - **代码建议**（需求流程或 AgentForge 引擎缺陷）点击 **创建草稿 PR** 后，由组织级的编码角色在 AgentForge 源码副本里实现并验证，PR 正文会附带需求 ID、关联 Run 列表与受影响仓库。请在运行 AgentForge 的机器上配置 GitHub CLI 登录和目标仓库写权限；默认目标是 `lizejiong/AgentForge`，内部镜像可用 `AGENTFORGE_SOURCE_REPO=owner/repo` 指定。
- **覆盖反查与配置入口**：需求下单个 Run 的运行详情页会显示「需求复盘覆盖」卡片（含最新结论、本仓结论与直达需求复盘的链接）。`config.yaml` 预留 `review.auto`（`off` / `on_failure` / `always`，默认 `off`），当前版本始终通过页面手动触发。
- 每个项目首次运行时，AgentForge 会把 YAML 中显式设置的角色规则和可发布步骤参数导入为项目初始版本。此后这些字段由 AgentForge 发布的版本管理，原 YAML 文件保留供追溯。如果后来修改了旧 YAML 中已导入的字段，日志会提示改在 AgentForge 页面维护。
- 可用 `AGENTFORGE_REVIEW_CLI` / `AGENTFORGE_REVIEW_MODEL` 配置专用评测执行器，用 `AGENTFORGE_REVIEW_FIX_CLI` / `AGENTFORGE_REVIEW_FIX_MODEL` 配置专用源码修复执行器。代码 PR 暂存 `src/`、`tests/`、`web/` 下受支持的改动，运行 Ruff 和非实时 Pytest 后记录检查结果。前端改动还需要 Node 和 pnpm，系统会重新构建并同时提交 Web 产物。无法完成检查时，草稿 PR 会在标题和正文顶部标明。
- 复盘和发布版本默认保存在全局组织配置旁的 `run-reviews.db`（包含 `reviews` 与 `review_runs` 反查表）。同一部署内的项目使用同一数据库，路径可通过 `AGENTFORGE_REVIEW_DB` 配置。打包部署可用 `AGENTFORGE_SOURCE_REVISION` 标记运行对应的源码提交。

## 环境要求

- **操作系统**：macOS 或 Linux（POSIX）
- **Python**：3.12+
- **Git**：系统 `git` CLI（目标仓库需为非空仓库，至少有 1 个初始提交）
- **外部 Coding Agent（多选一或混用）**：已安装并登录的 `claude`（Claude Code CLI）、`codex`（OpenAI Codex CLI）或 `agy`（Google Antigravity CLI）

---

## 安装

### 方式一：通过 `uv` / `pipx` 安装（推荐）

```bash
# 从源码目录安装为全局 CLI（提供 agentforge 与短别名 af）
uv tool install .
# 或
pipx install .
```

### 方式二：本地开发环境

```bash
uv venv
uv pip install -e ".[dev]"
```

---

## 快速开始

在目标存量 Git 仓库根目录执行：

```bash
# 1. 初始化配置（自动探测 Python / JS(TS) / Go 的构建/测试命令并更新 .gitignore）
af init

# 2. 环境预检：检查 Git 健康度及 Claude Code / Codex / Antigravity (`agy`) 能力矩阵
af doctor

# 3. 发起需求（推荐通过 Web 控制台 `af ui` 或 `af requirement` 统一管理单仓/多仓需求）
af ui --port 8765                                  # 启动单机本地 Web 控制台（仅监听 127.0.0.1，免装 Node.js）
af requirement project project.yaml                # 登记业务项目与仓库
af requirement create requirement.yaml --doc 需求.docx --doc 截图.png
af requirement analyze <requirement-id> > plan.json
af requirement approve <requirement-id> --plan plan.json
af requirement run <requirement-id>                # 按依赖派发各仓 Stage 2 → Stage 3

# 4. 仓内审批、观测与恢复（单仓 Run 运维命令）
af status                  # 查看当前工作区所有 Run
af review <run-id>         # 查看当前待审批草稿
af approve <run-id>        # 批准离开当前门禁（离开前强制重跑全套校验）
af reject <run-id> -m "请补充并发边界处理"
af logs <run-id> -f        # 实时跟踪脱敏事件流
af trace <run-id>          # 查看 AC → Task → Commit → 测试证据追溯矩阵
af cost <run-id>           # 查看外部 Agent 调用明细、耗时与费用
af resume <run-id>         # 中断或人工修复后幂等恢复
af cancel <run-id>         # 跨进程协作取消
af clean                   # 清理无占用的残留 Worktree
```

### Windows 原生运行

在用户可写的短路径检出 AgentForge。用 PowerShell 运行以下命令。纯 API 用例可用 `af e2e setup --api-only` 安装 Runner。

~~~powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\af.exe doctor --json --repo C:\work\orders
.\.venv\Scripts\af.exe e2e setup
.\.venv\Scripts\af.exe ui --repo C:\work\orders
~~~

可以设置 `AGENTFORGE_HUB` 将需求和验收状态放到本机短路径。Windows 使用 Job Object 回收进程树，Chromium 以启用沙箱的方式启动。Agent CLI 使用可直接执行的 `.exe`。AgentForge 将 Node 安装目录中的 npm 和 npx 入口解析为 Node 与对应的 JS 文件。`af init` 会提示自动探测到的不可执行命令，`af doctor --json` 将缺失命令和无法直接执行的入口分别列出。控制台将两种情况显示为「未找到」和「入口不支持」。遇到仅有 `.cmd` 或 `.bat` 的工具时，请使用可直接执行的工具入口，或将项目命令配置为 Node 与对应的 JS 文件。`agy` 认证查询超时时，预检会显示「认证检查超时」。

### 单机部署（Docker Compose，支持小团队共用与轻量主机）

支持将 AgentForge 作为单机服务部署在 Linux 主机或云服务器上（内置 `claude`、`codex`、`agy` 三大 CLI 与 `bubblewrap` 轻量进程沙箱），所有运行数据统一持久化在 `/data/agentforge`：

~~~bash
# 1. 复制环境变量模板并填写访问密码/账号、对外 URL、资源档位与模型凭据
cp .env.example .env

# 2. 启动单机服务（默认 e2e 镜像，包含 Node / Runner / Chromium / 三大 CLI）
docker compose up -d --build

# 3. 检查轻量健康接口（不触发外部 CLI 探针）
curl http://127.0.0.1:8767/api/healthz

# 4. 运维按需完成 CLI 与 GitHub 一次性登录（凭据已挂载命名卷持久化）
docker compose exec agentforge codex login --device-auth
docker compose exec agentforge gh auth login --hostname github.com
# 业务用户之后在 Web 「项目与仓库」内克隆和同步，无需进入容器
~~~

- **对外 HTTPS 与反向代理**：`compose.yaml` 默认仅绑定 `127.0.0.1:8767`，建议前挂 Caddy 或 Nginx 终结 HTTPS（参考 [deploy/Caddyfile.example](./deploy/Caddyfile.example) 与 [deploy/nginx.conf.example](./deploy/nginx.conf.example)），并在 `.env` 中配置 `AGENTFORGE_PUBLIC_URL`、`AGENTFORGE_TRUST_PROXY=true` 与 `AGENTFORGE_AUTH_MODE=simple`（开启极简 Cookie 登录与操作人审计）。
- **轻量机并发限流与沙箱**：通过 `AGENTFORGE_RESOURCE_PROFILE=light|medium|high` 控制全机并行 Run / Worktree / E2E 上限（4C8G 主机默认 `light`）；`AGENTFORGE_SANDBOX_BACKEND=bwrap` 在执行业务构建/单测（默认断网 `AGENTFORGE_SANDBOX_TEST_NET=none`）与 `claude-code`/`agy` 时启用 Linux 命名空间隔离与环境变量白名单。在开启 AppArmor 的 Ubuntu 24.04+ Linux 宿主机上，建议先执行一次 `sudo apparmor_parser -r -W docker/apparmor-agentforge`，并在 `.env` 中设置 `AGENTFORGE_APPARMOR_PROFILE=agentforge-sandbox`（无需放开宿主机全局 `apparmor_restrict_unprivileged_userns`）。
- **按需裁剪与多架构**：只部署控制台时设置 `AGENTFORGE_IMAGE_TARGET=console`；支持 `amd64` / `arm64` 构建，并可通过 `INSTALL_CLAUDE`、`INSTALL_CODEX`、`INSTALL_AGY` 开关裁剪内置 CLI。有官方 Codex 归档的离线构建环境可用 `docker build --build-context codex_archives=/path/to/archives --target e2e -t agentforge:e2e .`，再运行 `docker compose up -d --no-build`。
- **原生 CLI 远程监听**：本地 `af ui` 默认仅监听 `127.0.0.1:8765`（无登录）；如需直接作为裸机单机服务监听，可传 `af ui --host 0.0.0.0 --port 8767 --public-url https://af.example.com` 并配合 `.env` 中的 `AGENTFORGE_AUTH_MODE=simple` 使用。
- 容器以 UID/GID 1000 与 `init: true` 运行，配置 `restart: unless-stopped`；若服务重启导致运行中断，启动时会自动标记失锁的 `RUNNING` 任务供页面一键断点恢复（默认人工触发，设置 `AGENTFORGE_AUTO_RESUME_ON_RESTART=true` 可自动恢复）。

### 单机托管仓：日常操作与恢复

- 运维一次性设置 `AGENTFORGE_REPO_ROOT`（Compose 默认持久化 repos 数据卷）和 `AGENTFORGE_GIT_ALLOWED_HOSTS`，例如 `github.com,git.example.org:8443`。只允许 HTTPS 或受信任的 Git SSH 地址；不能在 URL 内填写账号密码/token、使用 `file://`、任意 refspec 或本机路径。SSH 由运维预配受信任 host key 与私钥/agent，GitHub 可用持久化 gh 登录或部署凭据；业务用户不要在页面输入凭据。
- 在控制台「项目与仓库」新建项目（可以先没有仓库），展开「托管远端仓库」，填写仓库 ID、Git URL、默认分支并克隆。失败可重试；临时克隆只有在服务端核实身份、未被进程使用后才允许确认清理。原有本地路径仓库仍可注册，始终不自动 Fetch 或删除。
- CLI 使用同一个登记服务：`af requirement repo clone sales orders https://github.com/example/orders.git --branch main`、`af requirement repo fetch sales orders --branch main`、`af requirement repo branches sales orders` 与 `af requirement repo list sales`。清理失败克隆需从 list 取得当前对象的身份，再运行 `af requirement repo cleanup sales orders --identity <identity>` 并确认。
- 建需求可读取远端分支与 SHA 预览；确认时仍重新 Fetch 并冻结实际提交，远端分支变化需要重新确认。以往已冻结的 commit 不因后来同步而变化。长操作后台执行，重启时按仓库/需求状态确认结果，而不是把任务消失视为成功。
- 托管仓通过 GitHub PR 交付，不直接在容器内合入基准分支。服务端记录受验 SHA 和实际 PR Head，失败时查询真实回执后再重试；其他 Git 远端支持同步，暂不自动创建 PR/MR。不会自动合并。
- 页面展示目标文件系统的可用空间；`AGENTFORGE_MIN_FREE_BYTES` 默认 2 GiB，低于阈值禁止新的重写入操作，已运行任务可收尾。正式验收证据不再按滚动数量删除；无法证明诊断产物可安全删除时也会保留，不自动清理用户仓、Worktree、pin 或数据库。
- 升级前停止服务并备份 Hub、仓库数据卷和必要配置，确认凭据卷和仓库卷仍挂载；不要删除命名卷或把托管目录重新登记为 local。重启后按页面状态重试，不直接修改 SQLite、远端标识或冻结 ref。需要回退时先确认运行停止、进程释放和备份恢复能力。

### 在网页按仓库选择 JDK、Node 与构建命令

同一台机器可同时服务不同技术栈。例如订单服务选 JDK 17，结算服务选 JDK 21，管理端选 Node 20。各仓库独立保存，用户无需切换服务器的全局环境。

1. 运维在 Compose 的 `AGENTFORGE_TOOLS_DIR`（默认 `./toolchains`）下放置可信的 Linux 发行包，容器将该目录只读挂载至 `/opt/agentforge-tools`。裸机部署设置 `AGENTFORGE_TOOLCHAINS_ROOT` 为绝对路径。工具目录须由管理员维护，不能放在业务工作区内或允许业务进程写入。版本标识由运维命名，保留旧目录以便恢复历史运行。
2. 在「项目仓库 → 构建环境」选择预装版本，可用模板填充安装、构建、静态检查、自检和测试命令。简单命令可直接填写，含空格的参数可用 `["python","-m","pytest","tests/order flow"]`。每行一条安装命令，按参数执行，不展开管道或环境变量，禁止填写密码、令牌。请仅向受信任的团队成员开放配置和运行权限。
3. 点击「检查环境」查看版本和入口提示。检查不会执行仓库脚本或验证远端推送权限。测试包装命令需明确报告格式与相对路径，如 Maven 的 `target/surefire-reports/TEST-*.xml` 或 Gradle 的 `build/test-results/test/TEST-*.xml`。仅 JUnit 文件名支持星号，不跨子目录。系统忽略未更新的文件，本轮报告缺失、为空或无法解析时不能据此自动通过。
4. 保存后，新需求和新修订复用配置。手动配置直接采用表单中的命令，安装留空即跳过，不复用软链接依赖或自动复制环境文件。选择「恢复继承」重新使用仓库与组织配置及自动探测。托管仓按本次冻结的提交读取构建配置。详情里的「本次构建环境」可核对提交、版本和命令。选择「系统环境」时版本随服务器变化，显式选择的工具则会在执行时复核版本及入口摘要，发生变化须恢复原安装或创建新修订。

| 工具 | 预装目录下的入口示例 |
| --- | --- |
| JDK | `jdk/17/bin/java` 与 `jdk/17/bin/javac` |
| Node.js | `node/20/bin/node` 与 `node/20/bin/npm` |
| Maven、Gradle | `maven/3.9/bin/mvn`、`gradle/8/bin/gradle` |
| pnpm、Yarn | `pnpm/9/bin/pnpm`、`yarn/1/bin/yarn` |

**前端项目的测试入口**

检测到改动仓使用 npm、pnpm 或 Yarn 的测试脚本时，网页会提示先配置「构建环境」。只读参考仓无需配置。可以保留原有 `test` 脚本，配置脚本实际输出的 JUnit XML 或 Jest JSON 路径，并让 Git 忽略报告目录。如果脚本没有额外的初始化步骤，也可以选择「直接运行 Vitest」或「直接运行 Jest」，由系统收集临时报告。请先在项目内安装对应的测试框架。仅日志模式只能用于诊断。

**验收与历史报告**

所有交付模式都要求测试命令成功、本轮结构化报告至少一个用例通过、没有失败或错误，且已配置的 E2E 检查没有失败。全部跳过、缺少报告或明细与汇总不一致都会阻止自动验收。独立验收只核对代码审查和测试结果，不评判需求覆盖。审批和交付时会核对归档测试证据，历史报告不满足条件时需要重新验收。仓库配置变更后需新建修订才会使用新配置。

显式报告请放在 Git 忽略的输出目录。运行前会暂存其中可识别的旧报告，因此重新生成相同的结果也能正常验收。其他路径要求文件内容发生变化，仅修改权限或时间戳无效。使用 `TEST-*.xml` 时，合法空套件不影响其他用例，任意一份新报告损坏或统计矛盾都会阻止自动验收。

本地合入与压缩合入都会核对交付分支、集成工作树和验收归档，并锁定合入的提交。交付分支增加了未经验证的代码时，请重新验收。

仅完整安装目录会出现在清单中，入口软链接必须指向同一安装目录内部。程序不下载工具链。业务命令与托管前端服务使用所选环境，平台 E2E Runner 保留自己的 Node。项目脚本自行指定绝对路径或另行切换工具时须由维护者核对。

### 需求范围与日常处理

- 克隆失败且分支填错时，先按页面提示清理已核实的临时目录，再「撤销登记并更正」。已就绪、被占用或被引用的仓库不可撤销。
- 多仓默认排除，逐仓选择改动或只读参考。标准交付至少选择一个改动仓库或「由分析建议」的仓库。「独立验收」选择基准和目标后点「预览变更」，检查提交与文件统计。空差异无法建档，预览后分支移动需要重新确认。
- 「运行中心」汇总未完成需求，显示当前资源占用。进入任务查看日志、审批、恢复或取消。联调问题已知归属时直接提交并勾选可写仓库，归属不明时可开启 AI 辅助定位。重新验收后再确认联调通过。

### E2E 接入和验收

- 业务仓提交测试 YAML、自定义节点和可选的前端启动脚本。 `af e2e init` 默认保留 `package.json`，需要在业务仓直接开发 Runner 时再传入 `--core-spec`。使用 npm 的项目提交 `package-lock.json`，Runner 在受验 worktree 中安装业务依赖。
- 托管固定端口模式保留 `["npm", "run", "dev"]` 形式的启动参数和就绪 URL。并发运行建议选择自动端口模式，由 AgentForge 从 `AGENTFORGE_E2E_PORT_RANGE` 租用 loopback 端口；服务必须显式绑定分配的端口，不能自动换端口。示例（Vite）：

  ~~~yaml
  frontend_service_mode: managed
  managed_port_mode: auto
  dev_server_command: ["npm", "run", "dev", "--", "--host", "{AF_E2E_HOST}", "--port", "{AF_E2E_PORT}", "--strictPort"]
  base_url: "http://{AF_E2E_HOST}:{AF_E2E_PORT}"
  dev_server_ready_url: "http://{AF_E2E_HOST}:{AF_E2E_PORT}/"
  ~~~

  自动模式只替换固定标记，也注入同名环境变量；不会发布业务端口。服务监听归属不可验证、端口池用尽或就绪异常时拒绝验收。外部模式填写已部署地址，由运行者确认部署与受验提交一致。登录凭据在单次运行时填写。
- Runner 随 AgentForge checkout 安装，自定义位置可用 `AGENTFORGE_E2E_RUNNER` 指定。浏览器安装与运行共用 `PLAYWRIGHT_BROWSERS_PATH`。Node 可通过 `NODE_EXTRA_CA_CERTS` 补充受信任的内部 CA。
- 正式验收记录受验提交、必跑用例和预期 Runner 版本。报告记录实际 Runner、Playwright、浏览器版本、录屏状态与失败证据。纯 API 用例无需浏览器。

仓库的公开退款测试通过需求派发执行，覆盖 API、浏览器退款、录屏、重试、敏感场景和旧快照失效。Windows 与 Docker 的实跑记录可在 GitHub Actions 查看。

### 用一条需求交付多个仓库

在本地控制台打开「需求工作台」，通过「项目仓库」登记业务项目及其本地 Git 仓库或远端托管 Git 仓库。新建需求时，可以直接输入说明、**`Ctrl+V` 粘贴页面截图**，或导入 Markdown、Word、PDF、YAML/JSON/Proto/SQL 及 PNG/JPG/WebP 截图（截图会直接提供给 Claude Code / Codex 多模态查看）。

为本次需求选择改动仓、只读参考仓和基准分支，或让 Agent 从候选仓中分析影响范围。基准分支在建档时解析为具体提交。分析会把任意非结构化输入统一整理成**企业标准多仓 PRD**（含背景与目标、仓库分工、需求清单 `REQ-*`、共享契约、验收标准 `AC-*` 与待澄清项）。审阅者可以直接在页面上确认澄清、输入修改意见让 AI 修订 PRD、复制/导出 Markdown，批准冻结后系统会按依赖启动各仓的 Run。

仓内验收完成后，在需求页执行跨仓验收。配置了联调命令时，命令在临时目录运行，各仓对应的受验提交位于 `repos/<repo_id>/`，完整组合记录在 `commit-matrix.json`。也可以提交外部环境的实测结果和实际运行提交。每条必选联调都有有效证据后，需求才显示「已验收」。

原始资料、批准计划和跨仓证据存放在 `~/.agentforge/hub/`，可用 `AGENTFORGE_HUB` 指定目录。每仓的 Run 继续由各自的仓库状态库管理，交付分支包含本仓冻结的统一标准 PRD、共享契约与原图参考。

CLI 示例在本地业务仓库中运行。项目文件中的相对仓库路径以项目文件目录为基准。

```yaml
# project.yaml
project_id: sales
name: 订单系统
repositories:
  - repo_id: orders
    path: ../orders
    base_ref: main
    description: 订单状态和订单 API
  - repo_id: payment
    path: ../payment
    base_ref: main
    description: 支付退款和回调
```

```yaml
# requirement.yaml
project_id: sales
title: 后台发起订单退款
candidates:
  - repo_id: orders
    role: write
  - repo_id: payment
    role: write
```

```bash
af requirement project project.yaml
af requirement create requirement.yaml --doc 退款需求.docx --doc 页面截图.png
af requirement analyze <requirement-id> > plan.json
af requirement approve <requirement-id> --plan plan.json
af requirement run <requirement-id>
af requirement status <requirement-id>
af requirement test <requirement-id> AC-FLOW
```

按 `analyze` 的输出审阅并编辑计划。CLI 中可以用 `af approve <run-id> --repo <仓库路径>` 处理仓内审批，再运行 `af requirement run` 推进后续仓库。外部联调在 YAML 或 JSON 中提供 `ac_id`、`versions`（仓库标识到实测提交的映射）、`passed` 和 `details`，然后执行 `af requirement evidence <requirement-id> <结果文件>`。公共规格需要调整时，用 `af requirement revise <requirement-id>` 新建修订草稿。

---

## 配置说明（`.agentforge/config.yaml`）

`af init` 会按仓库技术栈自动生成默认配置，你可以按需覆盖：

```yaml
schema_version: "0.1"

agent:
  # 统一全局默认（可在 ~/.agentforge/org-config.yaml 配置，所有项目/仓库默认继承；此处仅写本仓特例）
  defaults:
    cli: claude-code           # claude-code | codex | agy
    model: claude-sonnet-4-6   # 可选：不填则使用 CLI 默认模型
    reasoning_effort: null     # 可选：low | medium | high | xhigh
    skills: []                 # 所有岗位共享的协议层技能包名称

  # 7 个标准岗位可独立选 CLI、模型、推理深度、补充 prompt/rules、Skills 与受控 MCP（未填项自动继承 defaults）
  roles:
    analyst:                   # 多仓需求分析 / PRD
      model: claude-opus-4-6
    planner:                   # 轻量澄清 / Task DAG 规划
      model: claude-opus-4-6
    coder: {}                  # 业务编码 / 返工
    fixer:                     # CR 修复 / 冲突解决
      model: claude-haiku-4-5
    testgen:                   # 补齐自动化测试
      model: claude-haiku-4-5
    reviewer:                  # 独立 Code Review / 复审 / 分诊（可异构 CLI 交叉审查）
      cli: codex
      model: gpt-5.4
      reasoning_effort: high
    auditor:                   # 最终实证准出审计
      cli: codex
      model: gpt-5.4
      reasoning_effort: high

guardrails:
  hitl_mode: standard          # standard | auto
  max_parallel_worktrees: 3
  step_timeout_sec: 900
  command_timeout_sec: 600
  max_budget_usd: null

project:
  build: null
  lint: ["ruff", "check", "."]
  test: ["python", "-m", "pytest"]  # 直接测试入口可自动采集结构化用例证据
  e2e: null
  # 若使用 npm test / make test / 自定义脚本，建议显式指定结构化报告路径，避免因 raw_output 缺少用例证据导致必选 AC 标为 Unverifiable
  test_report:
    format: auto               # auto | junit | jest_json | go_json | raw_output
    output_path: null          # 例如: reports/junit.xml
  protected_paths:
    - ".github/workflows/**"
    - "package-lock.json"
    - "pnpm-lock.yaml"
    - "uv.lock"
  test_file_patterns:
    - "*_test.go"
    - "*.test.*"
    - "*.spec.*"
    - "test_*.py"
    - "*_test.py"
    - "tests/**"
    - "__tests__/**"
  worktree_bootstrap:
    symlinks: [".venv"]        # 仅挂载到读写任务 Worktree；只读临时 Worktree 严禁挂载可写软链
    copies: []
    env_files: []
    commands: []
```

---

## 外部资源治理与产物发布

组织在 `org-config.yaml` 的 `agent.mcps` 注册 MCP Provider。每个工具显式声明 `read`、`stateless` 或 `mutation`，凭证填环境变量名。业务项目从「外部资源」面板绑定目标和发布策略，也可在 `af requirement project` 的清单中填 `external_resources`。单仓可通过 `project.external_resource_ids` 缩小绑定范围。旧版 `access` 字段会触发配置错误。

```yaml
# org-config.yaml
agent:
  mcps:
    team-wiki:
      transport: http
      url: https://wiki.example.org/mcp
      categories: [wiki]
      operations:
        af_kb_search: {kind: read}
        af_kb_fetch: {kind: read}
        af_inspect: {kind: read}
        af_publish: {kind: mutation}
      credentials:
        read:
          env_vars: [WIKI_READ_TOKEN]
          http_headers:
            Authorization: "Bearer ${WIKI_READ_TOKEN}"
        publish:
          env_vars: [WIKI_PUBLISH_TOKEN]
          http_headers:
            Authorization: "Bearer ${WIKI_PUBLISH_TOKEN}"
```

规格分析可贴 Wiki 链接或文档 ID。人工确认需要写入澄清记录，CLI 可用 `af requirement confirm-clarification <req-id> <clarification-id> -m "<结论>"`。

编码 Task 把变更写入 `.agentforge/external-changes/<task-id>.yaml`，并在计划的 `external_change_targets` 中声明 `资源标识:对象标识`。载荷使用 `payload_or_path: {value: ...}` 或 `payload_or_path: {path: migrations/...}`。测试环境先跑 Build、Lint 和已配置的 `project.offline_test`，审批生效后执行 `project.test`。同一需求中的跨仓写入按物理目标和对象登记唯一责任 Run。启用正式 E2E 时，新版 Runner 会将外部环境版本随验收快照回传。

```text
af doctor --mcp-matrix
af external diff <run-id> --repo <仓库路径>
af external approve <run-id> --repo <仓库路径> --digest <审批摘要>
af external reject <run-id> --repo <仓库路径> --digest <审批摘要> -m "<返工意见>"
af requirement prod-plan <req-id>
af requirement prod-submit <req-id> <plan-id> --digest <审批摘要>
af requirement publish-status <req-id>
af requirement publish-retry <req-id>
```

生产提单需要当前验收证据与必需仓的远端非草稿 PR 回执，默认在 PR 合并后放行。带临时凭证的命令用 `--credential <资源标识>:<环境变量名>` 触发隐藏输入。Wiki 与 Git-Docs 可在冻结时发布批准过的摘要，正式交付后的 RAG 更新使用目的地 ACL 与谱系版本保护。同一谱系始终定位到同一发布资产。

Agent 工具由本地受信 stdio 代理提供，上游凭证留在内核侧。启用外部治理时，Codex 和 agy 使用独立临时配置目录，并通过 CLI 自身允许的认证环境变量启动新会话。生产、Wiki 与 RAG 的实际权限边界由 Team Provider 实现并接受 AgentForge 二次校验。协议、字段和设计见 [PRD-AF-004](./docs/PRD-external-resources.md) 与 [TD-AF-004](./docs/TD-external-resources.md)。

## 开发与测试

```bash
# 1. 代码风格检查
.venv/bin/ruff check src tests

# 2. 运行确定性内核单测、适配器离线回放与真实 Git 集成测试
.venv/bin/pytest -m "not live" -v

# 3. 本机真实 CLI 必测两项（需本机已安装并登录 claude / codex）
.venv/bin/pytest -m live -v

# 4. 重新构建内嵌 Web 前端（输出至 src/agentforge/ui_dist/）
cd web && pnpm install && pnpm build

# 5. 构建分发 wheel 包
uv build --wheel
```
