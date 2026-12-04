import React, { useState } from "react";
import { api, DoctorSnapshot, RunSnapshot } from "../api/client";

interface Props {
  doctor: DoctorSnapshot | null;
  runs: RunSnapshot[];
  onSelectRun: (runId: string) => void;
  onRefresh: () => void;
}

export const OverviewPage: React.FC<Props> = ({ doctor, runs, onSelectRun, onRefresh }) => {
  const [entryMode, setEntryMode] = useState("standard");
  const [hitlMode, setHitlMode] = useState("standard");
  const [reqText, setReqText] = useState("");
  const [manualSpec, setManualSpec] = useState("");
  const [baseRef, setBaseRef] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const handleLaunch = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!doctor) return;
    setSubmitting(true);
    setErr(null);
    try {
      const snap = await api.createRun({
        project_id: doctor.project_id,
        entry_mode: entryMode,
        hitl_mode: hitlMode,
        requirement_text: reqText,
        manual_spec_text: entryMode === "manual" ? manualSpec : "",
        base_ref: entryMode === "verify" && baseRef ? baseRef : undefined,
      });
      setReqText("");
      setManualSpec("");
      onRefresh();
      onSelectRun(snap.run_id);
    } catch (ex) {
      setErr(String(ex));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div>
      <h1>总览与发起（Overview）</h1>

      <div className="card">
        <h3>Doctor 能力矩阵</h3>
        {doctor ? (
          <>
            <div className="row" style={{ marginBottom: 12 }}>
              <span className={`badge ${doctor.git_ok ? "ok" : "err"}`}>
                Git: {doctor.git_ok ? `${doctor.orig_branch} @ ${doctor.head_sha?.slice(0, 8)}` : doctor.git_detail}
              </span>
              <span className="badge info">Project: {doctor.project_name} ({doctor.project_id})</span>
            </div>
            <table>
              <thead>
                <tr>
                  <th>适配器</th>
                  <th>版本</th>
                  <th>已安装</th>
                  <th>登录认证</th>
                  <th>只读限权</th>
                  <th>结构化输出</th>
                  <th>会话续聊</th>
                  <th>实时进度</th>
                </tr>
              </thead>
              <tbody>
                {doctor.adapters.map((a) => (
                  <tr key={a.cli_name}>
                    <td>{a.cli_name}</td>
                    <td>{a.cli_version}</td>
                    <td><span className={`badge ${a.installed ? "ok" : "err"}`}>{a.installed ? "已安装" : "未安装"}</span></td>
                    <td><span className={`badge ${a.authenticated ? "ok" : "warn"}`}>{a.authenticated ? "已认证" : a.auth_detail}</span></td>
                    <td><span className={`badge ${a.read_only_enforced ? "ok" : "err"}`}>{a.read_only_enforced ? "支持" : "不支持"}</span></td>
                    <td>{a.structured_output ? "支持" : "不支持"}</td>
                    <td>{a.session_resume ? "支持" : "不支持"}</td>
                    <td>{a.stream_progress ? "支持" : "不支持"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </>
        ) : (
          <p>正在加载 Doctor 预检结果...</p>
        )}
      </div>

      <div className="card">
        <h3>发起新需求 / 任务</h3>
        {err && <div className="alert err">{err}</div>}
        <form onSubmit={handleLaunch} style={{ display: "grid", gap: 10 }}>
          <div className="grid-2">
            <div>
              <label>运行模式</label>
              <select value={entryMode} onChange={(e) => setEntryMode(e.target.value)}>
                <option value="standard">standard (Stage 1 → 2 → 3)</option>
                <option value="lite">--lite (轻量计划 → 编码 → 验证)</option>
                <option value="manual">implement (手写方案 → Stage 2 → 3)</option>
                <option value="design">design (仅 Stage 1 规格)</option>
                <option value="verify">verify (仅 Stage 3 审查与测试)</option>
              </select>
            </div>
            <div>
              <label>HITL 模式</label>
              <select value={hitlMode} onChange={(e) => setHitlMode(e.target.value)}>
                <option value="standard">standard (关键门禁人工审批)</option>
                <option value="auto">auto (全自动流转)</option>
              </select>
            </div>
          </div>

          {entryMode !== "verify" && (
            <div>
              <label>需求描述</label>
              <textarea
                rows={3}
                value={reqText}
                onChange={(e) => setReqText(e.target.value)}
                placeholder="输入需求描述或 Bug 修复说明..."
              />
            </div>
          )}

          {entryMode === "manual" && (
            <div>
              <label>手写技术方案（Markdown 正文）</label>
              <textarea
                rows={5}
                value={manualSpec}
                onChange={(e) => setManualSpec(e.target.value)}
                placeholder="# 技术方案..."
              />
            </div>
          )}

          {entryMode === "verify" && (
            <div>
              <label>可选 --base Ref（默认自动取与 main 的 merge-base）</label>
              <input value={baseRef} onChange={(e) => setBaseRef(e.target.value)} placeholder="如 main 或 commit SHA" />
            </div>
          )}

          <div>
            <button className="primary" type="submit" disabled={submitting}>
              {submitting ? "发起中..." : "启动 WorkflowRun"}
            </button>
          </div>
        </form>
      </div>

      <div className="card">
        <h3>并行与历史 Run 列表</h3>
        <table>
          <thead>
            <tr>
              <th>Run Slug</th>
              <th>模式</th>
              <th>状态</th>
              <th>阶段 / 步骤</th>
              <th>集成分支</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {runs.map((r) => (
              <tr key={r.run_id}>
                <td>{r.run_slug}</td>
                <td>{r.entry_mode} / {r.hitl_mode}</td>
                <td>
                  <span className={`badge ${r.status === "COMPLETED" ? "ok" : r.status.includes("ESCALAT") || r.status.includes("CANCEL") ? "err" : "info"}`}>
                    {r.status}
                  </span>
                </td>
                <td>{r.current_stage} / {r.current_step}</td>
                <td><code>{r.integration_branch}</code></td>
                <td>
                  <button className="secondary" onClick={() => onSelectRun(r.run_id)}>打开监控</button>
                </td>
              </tr>
            ))}
            {runs.length === 0 && (
              <tr><td colSpan={6} style={{ color: "var(--muted)" }}>暂无运行记录</td></tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
};
