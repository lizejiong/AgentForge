import React, { useEffect, useState } from "react";
import { api, DiffSnapshot, RunSnapshot } from "../api/client";

interface Props {
  run: RunSnapshot | null;
  onRefresh: () => void;
}

export const ReviewPage: React.FC<Props> = ({ run, onRefresh }) => {
  const [diff, setDiff] = useState<DiffSnapshot | null>(null);
  const [findingsRaw, setFindingsRaw] = useState("");
  const [waiveId, setWaiveId] = useState("");
  const [waiveReason, setWaiveReason] = useState("");
  const [msg, setMsg] = useState<string | null>(null);

  useEffect(() => {
    if (!run) return;
    api.getDiff(run.run_id).then(setDiff).catch(() => setDiff(null));
    api
      .getArtifact(run.run_id, "verify/findings.yaml")
      .then((a) => setFindingsRaw(a.content))
      .catch(() => setFindingsRaw(""));
  }, [run?.run_id, run?.updated_at]);

  if (!run) return <div className="card">请先选择一个 Run。</div>;

  const handleWaive = async () => {
    if (!waiveId || !waiveReason) return;
    try {
      await api.waiveFinding(run.run_id, waiveId, waiveReason);
      setMsg(`已豁免 ${waiveId}`);
      setWaiveId("");
      setWaiveReason("");
      onRefresh();
    } catch (e) {
      setMsg(String(e));
    }
  };

  return (
    <div>
      <h1>Diff 与 Findings 审阅（Review）</h1>
      {msg && <div className="alert">{msg}</div>}

      <div className="grid-2">
        <div className="card">
          <h3>变更文件与统一 Diff</h3>
          {diff ? (
            <>
              <div style={{ marginBottom: 8, fontSize: 12, color: "var(--muted)" }}>
                <code>{diff.base_commit_sha.slice(0, 8)}</code> .. <code>{diff.head_sha.slice(0, 8)}</code> ({diff.changed_files.length} 个文件)
              </div>
              <ul style={{ maxHeight: 140, overflowY: "auto", fontSize: 12 }}>
                {diff.changed_files.map((f) => (
                  <li key={f}><code>{f}</code></li>
                ))}
              </ul>
              <pre className="code" style={{ maxHeight: 420, overflowY: "auto" }}>
                {diff.unified_diff || "（无变更）"}
              </pre>
            </>
          ) : (
            <p>暂无 Diff 数据</p>
          )}
        </div>

        <div className="card">
          <h3>Code Review Findings</h3>
          <pre className="code" style={{ maxHeight: 360, overflowY: "auto" }}>
            {findingsRaw || "尚未生成 findings.yaml"}
          </pre>

          {run.hitl_mode === "standard" && (
            <div style={{ marginTop: 12, display: "grid", gap: 8 }}>
              <h4>豁免 Major Finding（仅 standard 模式）</h4>
              <input
                value={waiveId}
                onChange={(e) => setWaiveId(e.target.value)}
                placeholder="Finding ID，如 FND-001"
              />
              <input
                value={waiveReason}
                onChange={(e) => setWaiveReason(e.target.value)}
                placeholder="豁免理由..."
              />
              <button className="secondary" onClick={handleWaive}>提交豁免</button>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
