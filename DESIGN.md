# AgentForge Web 控制台视觉与交互设计规范

本文件是 `web/`（AgentForge 单机本地 Web 控制台）的唯一视觉设计事实源。修改 `web/` 样式或组件前必须阅读本规范。

---

## 1. 设计定位与总体气质

- **产品定位**：面向研发与架构师的工程级交付控制台（本地 `127.0.0.1` 运行，随 Python wheel 打包免 Node.js）。
- **视觉气质**：克制、清晰、高信息密度的工程工作台——以中性 Slate 灰阶承载内容层级，以冷色 Sky Blue 作为主操作与聚焦强调色，用语义色清晰区分验收通过、警告/等待审批与阻断失败。
- **轻量无重型框架**：不引入 Ant Design / MUI 等重型 UI 组件库，保持 React + TypeScript + 原生语义化 HTML + CSS Variables 的极简实现，确保构建产物体积小、启动快。

---

## 2. 色彩与双主题令牌（唯一来源：`web/src/styles.css`）

所有颜色必须通过 CSS 变量引用，**严禁在组件内联样式或新增 CSS 中硬编码裸色值**，以确保 `data-theme="light"` 与 `data-theme="dark"` 双主题无缝切换。

### 2.1 基础表面与文字

| 语义令牌 | Light (`data-theme="light"`) | Dark (`data-theme="dark"`) | 用途 |
| --- | --- | --- | --- |
| `--bg` | `#f4f6f9` | `#0b111b` | 页面画布底色 |
| `--surface` | `#ffffff` | `#111927` | 卡片、抽屉、主内容容器 |
| `--surface-subtle` | `#f8fafc` | `#162133` | 次级面板、表格表头、只读区块 |
| `--surface-hover` | `#f1f5f9` | `#1d2b42` | 悬停态背景 |
| `--border` / `--border-strong` | `#e2e8f0` / `#cbd5e1` | `#22324a` / `#324766` | 1px 细边框与强调分割线 |
| `--text` | `#0f172a` | `#f1f5f9` | 主标题与正文 |
| `--text-secondary` | `#334155` | `#cbd5e1` | 次级说明文字 |
| `--muted` | `#64748b` | `#8ea2bd` | 元数据、时间戳、辅助标签 |

### 2.2 品牌强调与语义状态

| 语义令牌 | Light | Dark | 用途 |
| --- | --- | --- | --- |
| `--accent` / `--accent-hover` | `#0369a1` / `#075985` | `#38bdf8` / `#7dd3fc` | 主按钮、链接、选中态 |
| `--accent-soft` / `--accent-border` | `#e0f2fe` / `#bae6fd` | `rgba(56,189,248,0.14)` / `rgba(56,189,248,0.32)` | 运行中/高亮标签底色与边框 |
| `--good` / `--good-soft` | `#047857` / `#ecfdf5` | `#34d399` / `rgba(16,185,129,0.14)` | `PASS`、已验收、检查通过 |
| `--warning` / `--warning-soft` | `#b45309` / `#fffbeb` | `#fbbf24` / `rgba(245,158,11,0.14)` | `PAUSED_HITL`、待澄清、`Unverifiable` |
| `--danger` / `--danger-soft` | `#be123c` / `#fff1f2` | `#fb7185` / `rgba(244,63,94,0.14)` | `FAILED`、`Blocker`、门禁拦截、破坏性操作 |
| `--code-bg` / `--code-border` | `#f1f5f9` / `#e2e8f0` | `#172336` / `#263854` | 代码块、Diff、日志与 CLI 命令展示 |

---

## 3. 排版与几何尺度

- **字体栈**：
  - 无衬线 UI：`--font-sans`（`Inter` → 系统无衬线 → `PingFang SC` / `Microsoft YaHei`），基准字号 `14px`，行高 `1.55`；
  - 等宽技术信息：`--font-mono`（`Cascadia Code` / `JetBrains Mono` / `Fira Code`），用于 Commit SHA、Run ID、文件路径、命令输出、Diff 与 JSON/YAML 契约。
- **标题层级**：`h1`（`clamp(20px, 2.2vw, 26px)`）、`h2`（`15px`）、`h3`（`14.5px`）、`h4`（`13.5px`），避免营销型超大字号。
- **圆角与阴影**：
  - 仅使用三个标准圆角令牌：`--radius-sm`（`7px`，按钮/输入框/标签）、`--radius`（`12px`，卡片/面板）、`--radius-lg`（`14px`，弹窗/大容器）；
  - 优先用 `1px solid var(--border)` 和表面对比表达层级，克制使用 `--shadow-xs` / `--shadow-sm` / `--shadow-md`，严禁重型弥散阴影或高饱和装饰渐变。

---

## 4. 前端分层与组件约定

- **单向分层**：`pages/`（路由与状态装配） → `requirements/` / `run/` / `review/` / `components/`（领域视图与交互组件） → `api/`（集中 HTTP/SSE 封装与投影类型） → `styles.css`（样式与令牌）。
- **严禁前端重演领域决策**：前端只消费后端投影与触发命令，不在浏览器端重复实现门禁校验、状态机流转或质量结论推导。
- **交互一致性**：
  - 所有主操作按钮统一最小高度 `34px`，禁用态必须明确降低透明度并禁止点击；
  - 审批、打回、取消、合并、发布配置等状态变更操作必须提供明确的进行中反馈与错误提示；
  - 新增样式优先复用现有语义类名与令牌，避免为单个局部页面新增级联覆盖补丁。
