import { useState } from "react";
import { api, RunEvaluation } from "../api/client";
import { formatDuration, stepName } from "./model";

const scoreParts = [
  ["retries", "重试", 20],
  ["duration", "耗时", 15],
  ["tokens", "Token", 15],
  ["artifacts", "产出与完成状态", 50],
] as const;

export function RunEvaluationPanel({ runId, evaluation, onRefresh }: {
  runId: string;
  evaluation: RunEvaluation;
  onRefresh: () => void;
}) {
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");

  const apply = async (id: string) => {
    setPending(true);
    setError("");
    setMessage("");
    try {
      const result = await api.applyOptimization(runId, id);
      setMessage(result.message);
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      onRefresh();
      setPending(false);
    }
  };

  return (
    <section className="panel artifact-preview" aria-label="运行复盘">
      <h2>运行复盘 · {evaluation.score}/100</h2>
      <div className="file-chips">
        {scoreParts.map(([key, label, max]) => (
          <span className="file-chip" key={key}>{label} {evaluation.points[key]}/{max}</span>
        ))}
      </div>
      <p>
        重试 {evaluation.retries} 次 · 调用累计耗时 {formatDuration(evaluation.duration_ms)} ·
        Token {evaluation.tokens?.toLocaleString() ?? "未上报"}（{evaluation.token_calls_reported}/{evaluation.invocation_count} 次调用上报） ·
        关键产物 {evaluation.present_artifacts.length}/{evaluation.expected_artifacts.length}
      </p>
      {evaluation.stopped_at && <p>停止位置：{evaluation.stopped_at}{evaluation.stop_reason && <> · {evaluation.stop_reason}</>}</p>}
      <details>
        <summary>查看卡点与产物</summary>
        {evaluation.bottlenecks.map((row) => (
          <p key={JSON.stringify([row.step, row.role])}>
            <strong>{stepName(row.step)} · {row.role}</strong>
            {" · "}{row.retries} 次重试 · {row.failures} 次失败 · {formatDuration(row.duration_ms)} · {row.tokens.toLocaleString()} 已记录 Token
            {row.triggers.length > 0 && <> · {row.triggers.join("、")}</>}
            {row.prompt_ids.length > 0 && <> · Prompt {row.prompt_ids.join("、")}</>}
            {row.error && <><br />{row.error}</>}
          </p>
        ))}
        <ul>
          {evaluation.expected_artifacts.map((path) => (
            <li key={path}><code>{path}</code> · {evaluation.present_artifacts.includes(path) ? "已生成" : "缺失"}</li>
          ))}
        </ul>
      </details>
      <h3>配置优化建议</h3>
      {evaluation.suggestions.length === 0 && <p className="muted">当前记录没有可应用的建议。</p>}
      {evaluation.suggestions.map((item) => (
        <article className="finding-card" key={item.id}>
          <div><code>{item.target}</code> · {stepName(item.step)}</div>
          <p>追加：{item.addition}</p>
          <button type="button" className="secondary" disabled={pending} onClick={() => void apply(item.id)}>
            确认写入仓库配置
          </button>
        </article>
      ))}
      {message && <p className="notice good" role="status">{message}</p>}
      {error && <p className="notice danger" role="alert">{error}</p>}
    </section>
  );
}
