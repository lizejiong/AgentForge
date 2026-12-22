import { useState, type FormEvent } from "react";
import { api, type AuthState } from "../api/client";
import { BrandMark } from "./Icons";

export function LoginView({
  auth,
  onAuthenticated,
}: {
  auth: AuthState;
  onAuthenticated: (next: AuthState) => void;
}) {
  const singlePasswordOnly = Boolean(auth.single_password_only);
  const [username, setUsername] = useState(singlePasswordOnly ? "admin" : "");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!password) return;
    setBusy(true);
    setError("");
    try {
      const next = await api.login(singlePasswordOnly ? "admin" : username.trim(), password);
      onAuthenticated(next);
    } catch (cause) {
      setError((cause as Error).message || "登录失败，请检查账号或口令。");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="login-shell">
      <form className="panel login-card form-stack" onSubmit={submit}>
        <div className="login-brand">
          <BrandMark size={26} />
          <div>
            <h1>{auth.instance_name || "AgentForge"}</h1>
            <p className="muted">单机交付控制台 · 请登录以继续访问</p>
          </div>
        </div>

        {!singlePasswordOnly && (
          <label className="field-label">
            <span>用户名</span>
            <input
              required
              autoFocus
              autoComplete="username"
              placeholder="输入账号名"
              value={username}
              onChange={(event) => setUsername(event.target.value)}
            />
          </label>
        )}

        <label className="field-label">
          <span>{singlePasswordOnly ? "访问口令" : "密码"}</span>
          <input
            type="password"
            required
            autoFocus={singlePasswordOnly}
            autoComplete="current-password"
            placeholder="输入密码"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
          />
        </label>

        {error && (
          <p className="notice danger" role="alert">
            {error}
          </p>
        )}

        <button type="submit" className="primary" disabled={busy}>
          {busy ? "正在验证…" : "登录控制台"}
        </button>
      </form>
    </div>
  );
}
