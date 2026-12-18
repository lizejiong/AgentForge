# AgentForge E2E 验收

在业务仓提交 `e2e/specs/` 的用例和 `e2e/nodes/index.mjs` 的自定义节点。节点工厂接收 Runner 提供的 `defineNode` 和 `z`。前端托管模式使用仓库的启动脚本，浏览器和后端 API 使用同源入口。

在 AgentForge 检出目录执行 `af e2e setup`，然后在需求控制台登记业务仓及被测地址。纯 API 环境使用 `af e2e setup --api-only`。使用 npm 的业务仓提交 `package-lock.json`，AgentForge 在隔离 worktree 中安装对应版本的依赖。

命令参数以数组填写。登录密码、Cookie 和视觉模型 Key 在单次运行时提供。验收结果和录屏从需求控制台查看。
