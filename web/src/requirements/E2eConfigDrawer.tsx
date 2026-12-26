import { CommandInput } from "../components/CommandInput";
import { Drawer } from "../components/Drawer";

export interface E2eConfigState {
  frontendMode: "external" | "managed";
  managedPortMode: "fixed" | "auto";
  baseUrl: string;
  backendUrl: string;
  devServerCommand: string;
  devServerReadyUrl: string;
  devServerEnvText: string;
  authMode: "none" | "cookie" | "password";
  authCookie: string;
  loginUrl: string;
  authUser: string;
  authPass: string;
  openaiBaseUrl: string;
  midsceneModelName: string;
  openaiApiKey: string;
  e2eEnvText: string;
}

export function E2eConfigDrawer({
  open,
  config,
  hasProjectDefaults,
  savingDefaults,
  notice,
  error,
  onChange,
  onSaveDefaults,
  onClose,
}: {
  open: boolean;
  config: E2eConfigState;
  hasProjectDefaults: boolean;
  savingDefaults: boolean;
  notice: string;
  error: string;
  onChange: <K extends keyof E2eConfigState>(key: K, value: E2eConfigState[K]) => void;
  onSaveDefaults: () => void;
  onClose: () => void;
}) {
  return (
    <Drawer
      open={open}
      size="md"
      title="E2E 验收环境设置"
      subtitle={
        hasProjectDefaults
          ? "已加载项目默认配置；修改非敏感项后可保存为项目默认值。"
          : "配置被测服务与认证方式，保存后后续需求可直接复用。"
      }
      onClose={onClose}
      footer={
        <div className="e2e-drawer-footer">
          <button
            type="button"
            className="button ghost"
            disabled={savingDefaults}
            onClick={onSaveDefaults}
          >
            {savingDefaults ? "保存中..." : "保存为项目默认"}
          </button>
          <button type="button" className="button primary" onClick={onClose}>
            完成
          </button>
        </div>
      }
    >
      <div className="form-stack e2e-drawer-content">
        {error && <p className="error">{error}</p>}
        {notice && <p className="e2e-notice-banner">{notice}</p>}

        {/* Section 1: Target Service */}
        <section className="e2e-config-section">
          <div className="e2e-config-section-title">被测服务</div>

          <div className="form-stack">
            <span className="field-label">前端启动方式</span>
            <div className="e2e-segmented" role="radiogroup" aria-label="前端启动方式">
              <button
                type="button"
                className={config.frontendMode === "external" ? "is-active" : ""}
                onClick={() => {
                  onChange("frontendMode", "external");
                  if (config.managedPortMode === "auto") {
                    onChange("managedPortMode", "fixed");
                    if (/\{AF_E2E_(HOST|PORT)\}/.test(config.baseUrl)) onChange("baseUrl", "");
                    if (/\{AF_E2E_(HOST|PORT)\}/.test(config.devServerReadyUrl)) onChange("devServerReadyUrl", "");
                    if (/\{AF_E2E_(HOST|PORT)\}/.test(config.loginUrl)) onChange("loginUrl", "");
                  }
                }}
              >
                外部已启动服务
              </button>
              <button
                type="button"
                className={config.frontendMode === "managed" ? "is-active" : ""}
                onClick={() => onChange("frontendMode", "managed")}
              >
                自动启动本地服务
              </button>
            </div>
          </div>

          <label className="form-stack">
            <span className="field-label">前端访问地址 *</span>
            <input
              type={config.frontendMode === "managed" && config.managedPortMode === "auto" ? "text" : "url"}
              value={config.baseUrl}
              onChange={(e) => onChange("baseUrl", e.target.value)}
              placeholder="http://127.0.0.1:5173"
              required
            />
          </label>

          {config.frontendMode === "managed" && (
            <div className="e2e-config-grid">
              <label className="form-stack">
                <span className="field-label">端口分配</span>
                <select value={config.managedPortMode} onChange={e => {
                  const mode = e.target.value as "fixed" | "auto";
                  onChange("managedPortMode", mode);
                  if (mode === "auto") {
                    onChange("baseUrl", "http://{AF_E2E_HOST}:{AF_E2E_PORT}");
                    onChange("devServerReadyUrl", "");
                  } else {
                    if (/\{AF_E2E_(HOST|PORT)\}/.test(config.baseUrl)) onChange("baseUrl", "");
                    if (/\{AF_E2E_(HOST|PORT)\}/.test(config.devServerReadyUrl)) onChange("devServerReadyUrl", "");
                    if (/\{AF_E2E_(HOST|PORT)\}/.test(config.loginUrl)) onChange("loginUrl", "");
                  }
                }}>
                  <option value="fixed">固定端口（兼容已有配置）</option>
                  <option value="auto">自动分配独立端口（推荐并发使用）</option>
                </select>
                {config.managedPortMode === "auto" && <span className="field-hint">启动命令必须显式使用 AF_E2E_HOST / AF_E2E_PORT，并禁止自动换端口。例如 Vite：npm run dev -- --host {"{AF_E2E_HOST}"} --port {"{AF_E2E_PORT}"} --strictPort</span>}
              </label>
              <label className="form-stack">
                <span className="field-label">本地启动命令</span>
                <CommandInput
                  value={config.devServerCommand}
                  onChange={(value) => onChange("devServerCommand", value)}
                  placeholder="npm run dev"
                />
                <span className="field-hint">可直接输入命令。含空格的参数加引号，复杂参数可用 JSON 数组。</span>
              </label>

              <label className="form-stack">
                <span className="field-label">就绪探测地址（可选）</span>
                <input
                  type={config.managedPortMode === "auto" ? "text" : "url"}
                  value={config.devServerReadyUrl}
                  onChange={(e) => onChange("devServerReadyUrl", e.target.value)}
                  placeholder="默认与前端访问地址相同"
                />
              </label>
            </div>
          )}

          <label className="form-stack">
            <span className="field-label">
              后端服务地址（可选）
              <span
                className="e2e-help-tip"
                title="会以 E2E_BACKEND_URL 注入测试进程与本地前端服务，用于 Vite/Webpack 同源代理转发 API 并保持 Cookie 同源。"
              >
                ?
              </span>
            </span>
            <input
              type="url"
              value={config.backendUrl}
              onChange={(e) => onChange("backendUrl", e.target.value)}
              placeholder="http://127.0.0.1:8000 或测试环境 API 地址"
            />
          </label>
        </section>

        {/* Section 2: Authentication */}
        <section className="e2e-config-section">
          <div className="e2e-config-section-title">
            登录认证
            <span className="field-hint">凭据仅本次运行有效，不会持久化</span>
          </div>

          <div className="e2e-segmented" role="radiogroup" aria-label="登录认证方式">
            <button
              type="button"
              className={config.authMode === "none" ? "is-active" : ""}
              onClick={() => onChange("authMode", "none")}
            >
              无需登录
            </button>
            <button
              type="button"
              className={config.authMode === "cookie" ? "is-active" : ""}
              onClick={() => onChange("authMode", "cookie")}
            >
              Cookie
            </button>
            <button
              type="button"
              className={config.authMode === "password" ? "is-active" : ""}
              onClick={() => onChange("authMode", "password")}
            >
              账号密码
            </button>
          </div>

          {config.authMode === "cookie" && (
            <label className="form-stack">
              <span className="field-label">临时 Cookie</span>
              <input
                type="password"
                autoComplete="off"
                value={config.authCookie}
                onChange={(e) => onChange("authCookie", e.target.value)}
                placeholder="session_id=xxx; csrf_token=yyy"
              />
            </label>
          )}

          {config.authMode === "password" && (
            <div className="e2e-config-grid">
              <label className="form-stack">
                <span className="field-label">登录接口路径</span>
                <input
                  type="text"
                  value={config.loginUrl}
                  onChange={(e) => onChange("loginUrl", e.target.value)}
                  placeholder="/api/login"
                />
              </label>
              <label className="form-stack">
                <span className="field-label">测试账号</span>
                <input
                  type="text"
                  autoComplete="off"
                  value={config.authUser}
                  onChange={(e) => onChange("authUser", e.target.value)}
                  placeholder="qa_user"
                />
              </label>
              <label className="form-stack">
                <span className="field-label">测试密码</span>
                <input
                  type="password"
                  autoComplete="new-password"
                  value={config.authPass}
                  onChange={(e) => onChange("authPass", e.target.value)}
                  placeholder="••••••••"
                />
              </label>
            </div>
          )}
        </section>

        {/* Section 3: Advanced (Collapsed by default) */}
        <details className="e2e-advanced-details">
          <summary>高级选项（视觉模型与附加环境变量，通常无需填写）</summary>
          <div className="form-stack e2e-advanced-body">
            <div className="e2e-config-grid">
              <label className="form-stack">
                <span className="field-label">视觉模型接口地址</span>
                <input
                  type="url"
                  value={config.openaiBaseUrl}
                  onChange={(e) => onChange("openaiBaseUrl", e.target.value)}
                  placeholder="留空则继承服务端默认"
                />
              </label>
              <label className="form-stack">
                <span className="field-label">视觉模型名称</span>
                <input
                  type="text"
                  value={config.midsceneModelName}
                  onChange={(e) => onChange("midsceneModelName", e.target.value)}
                  placeholder="例如 gpt-4o / qwen-vl-max"
                />
              </label>
            </div>

            <label className="form-stack">
              <span className="field-label">视觉模型 API Key（仅本次运行有效）</span>
              <input
                type="password"
                autoComplete="off"
                value={config.openaiApiKey}
                onChange={(e) => onChange("openaiApiKey", e.target.value)}
                placeholder="留空则使用服务端环境变量"
              />
            </label>

            <label className="form-stack">
              <span className="field-label">附加环境变量（可选，每行 KEY=VALUE）</span>
              <textarea
                rows={2}
                value={config.e2eEnvText}
                onChange={(e) => onChange("e2eEnvText", e.target.value)}
                placeholder="仅当测试脚本明确读取自定义变量时填写，否则留空"
              />
            </label>

            {config.frontendMode === "managed" && (
              <label className="form-stack">
                <span className="field-label">本地前端附加环境变量（可选，每行 KEY=VALUE）</span>
                <textarea
                  rows={2}
                  value={config.devServerEnvText}
                  onChange={(e) => onChange("devServerEnvText", e.target.value)}
                  placeholder="仅需额外注入本地前端启动环境时填写，否则留空"
                />
              </label>
            )}
          </div>
        </details>
      </div>
    </Drawer>
  );
}
