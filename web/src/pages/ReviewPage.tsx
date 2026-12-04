import React, { useEffect, useState } from "react";
import { api, DiffSnapshot, FindingItem, RunSnapshot } from "../api/client";

interface Props {
  run: RunSnapshot | null;
  onRefresh: () => void;
}

const DiffViewer: React.FC<{ diffText: string }> = ({ diffText }) => {
  if (!diffText) return <p style={{ color: "var(--muted)" }}>（无变更）</p>;
  return (
    <div className="diff-view">
      {diffText.split("\n").map((line, idx) => {
        let cls = "diff-line";
        if (line.startsWith("diff --git ") || line.startsWith("+++ ") || line.startsWith("--- ")) {
          cls += " diff-file";
        } else if (line.startsWith("@@")) {
          cls += " diff-hunk";
        } else if (line.startsWith("+")) {
          cls += " diff-add";
        } else if (line.startsWith("-")) {
          cls += " diff-del";
        }
        return (
          <div key={idx} className={cls}>
            {line || " "}
          </div>
        );
      })}
    </div>
  );
};

export const ReviewPage: React.FC<Props> = ({ run, onRefresh }) => {
  const [diff, setDiff] = useState<DiffSnapshot | null>(null);
  const [findings, setFindings] = useState<FindingItem[]>([]);
  const [findingsSummary, setFindingsSummary] = useState("");
  const [waiveReasons, setWaiveReasons] = useState<Record<string, string>>({});
  const [msg, setMsg] = useState<string | null>(null);

  const loadData = () => {
    if (!run) return;
    api.getDiff(run.run_id).then(setDiff).catch(() => setDiff(null));
    api
      .getFindings(run.run_id)
      .then((res) => {
        setFindings(res.findings);
        setFindingsSummary(res.summary);
      })
      .catch(() => {
        setFindings([]);
        setFindingsSummary("");
      });
  };

  useEffect(() => {
    loadData();
  }, [run?.run_id, run?.updated_at]);

  if (!run) return <div className="card">请先选择一个 Run。</div>;

  const handleWaive = async (fndId: string) => {
    const reason = (waiveReasons[fndId] || "").trim();
    if (!reason) {
      setMsg("请先填写豁免理由");
      return;
    }
    try {
      await api.waiveFinding(run.run_id, fndId, reason);
      setMsg(`已豁免 ${fndId}`);
      loadData();
      onRefresh();
    } catch (e) {
      setMsg(String(e));
    }
  };

  const sevBadge = (sev: FindingItem["severity"]) =>
    sev === "Blocker" || sev === "Critical" ? "err" : sev === "Major" ? "warn" : "info";

  return (
    <div>
      <h1>Diff 与 Findings 审阅（Review）</h1>
      {msg && <div className="alert">{msg}</div>}

      <div className="grid-2">
        <div className="card">
          <h3>变更文件与高亮 Diff</h3>
          {diff ? (
            <>
              <div style={{ marginBottom: 8, fontSize: 12, color: "var(--muted)" }}>
                <code>{diff.base_commit_sha.slice(0, 8)}</code> .. <code>{diff.head_sha.slice(0, 8)}</code>（{diff.changed_files.length} 个文件）
              </div>
              <ul style={{ maxHeight: 130, overflowY: "auto", fontSize: 12 }}>
                {diff.changed_files.map((f) => (
                  <li key={f}><code>{f}</code></li>
                ))}
              </ul>
              <DiffViewer diffText={diff.unified_diff} />
            </>
          ) : (
            <p>暂无 Diff 数据</p>
          )}
        </div>

        <div className="card">
          <h3>Code Review Findings（{findings.length}）</h3>
          {findingsSummary && <p style={{ fontSize: 13, color: "var(--muted)" }}>{findingsSummary}</p>}
          {findings.length === 0 ? (
            <p style={{ color: "var(--muted)" }}>暂无 Finding 记录</p>
          ) : (
            findings.map((f) => (
              <div key={f.id} className="finding-card">
                <div className="row" style={{ justifyContent: "space-between", marginBottom: 6 }}>
                  <div className="row">
                    <strong><code>{f.id}</code></strong>
                    <span className={`badge ${sevBadge(f.severity)}`}>{f.severity}</span>
                    <span className={`badge ${f.status === "verified" || f.status === "waived" ? "ok" : "warn"}`}>
                      {f.status}
                    </span>
                  </div>
                  <code style={{ fontSize: 11 }}>{f.file}{f.line ? `:${f.line}` : ""}</code>
                </div>
                <div style={{ fontWeight: 600 }}>{f.title}</div>
                <div style={{ marginTop: 4, color: "var(--muted)" }}>{f.description}</div>
                {f.suggestion && (
                  <div style={{ marginTop: 4, fontSize: 12 }}>建议：{f.suggestion}</div>
                )}
                <div style={{ marginTop: 6, fontSize: 11, color: "var(--muted)" }}>
                  根因：<code>{f.root_cause}</code>
                  {f.fixed_in_commit && <> · 修复提交：<code>{f.fixed_in_commit.slice(0, 8)}</code></>}
                  {f.verified_in_round && <> · 复审轮次：R{f.verified_in_round}</>}
                  {f.waiver_reason && <> · 豁免理由：{f.waiver_reason}</>}
                </div>

                {run.hitl_mode === "standard" && f.severity === "Major" && f.status === "open" && (
                  <div className="row" style={{ marginTop: 8 }}>
                    <input
                      value={waiveReasons[f.id] ?? ""}
                      onChange={(e) => setWaiveReasons((prev) => ({ ...prev, [f.id]: e.target.value }))}
                      placeholder="填写 Major 豁免理由..."
                      style={{ flex: 1, fontSize: 12 }}
                    />
                    <button className="secondary" onClick={() => handleWaive(f.id)}>豁免</button>
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
};
