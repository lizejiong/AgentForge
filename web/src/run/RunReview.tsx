import { useEffect, useState } from "react";
import { api, DiffSnapshot, FindingsResponse, RunSnapshot } from "../api/client";
import { CopyChip } from "../components/CopyChip";

function DiffViewer({ diffText, wrapLines }: { diffText: string; wrapLines: boolean }) {
  if (!diffText) return <p className="empty-state">没有符合当前范围的变更。</p>;
  return (
    <div className={`diff-view ${wrapLines ? "wrapped" : ""}`.trim()} aria-label="代码差异" tabIndex={0}>
      {diffText.split("\n").map((line, index) => {
        let tone = "";
        if (/^(diff --git |\+\+\+ |--- )/.test(line)) tone = "diff-file";
        else if (line.startsWith("@@")) tone = "diff-hunk";
        else if (line.startsWith("+")) tone = "diff-add";
        else if (line.startsWith("-")) tone = "diff-del";
        return (
          <div key={index} className={`diff-line ${tone}`.trim()}>
            {line || " "}
          </div>
        );
      })}
    </div>
  );
}

export function RunDiff({ runId, revision }: { runId: string; revision: string }) {
  const [includeArtifacts, setIncludeArtifacts] = useState(false);
  const [wrapLines, setWrapLines] = useState(false);
  const [diff, setDiff] = useState<DiffSnapshot | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    const abort = new AbortController();
    setError("");
    setDiff(null);
    api
      .getDiff(runId, includeArtifacts, abort.signal)
      .then((result) => {
        if (!abort.signal.aborted) setDiff(result);
      })
      .catch((cause: Error) => {
        if (!abort.signal.aborted) setError(cause.message);
      });
    return () => abort.abort();
  }, [runId, revision, includeArtifacts]);

  return (
    <section className="artifact-preview" aria-label="代码差异">
      <div className="artifact-doc-header">
        <div className="artifact-doc-title">
          <h3>代码差异</h3>
          {diff && <span className="badge">{diff.changed_files.length} 个变更文件</span>}
        </div>
        <div className="inline-actions">
          <button
            type="button"
            className="secondary compact"
            aria-pressed={wrapLines}
            onClick={() => setWrapLines((v) => !v)}
          >
            {wrapLines ? "取消换行" : "自动换行"}
          </button>
          <div className="segmented" aria-label="改动范围">
            <button type="button" aria-pressed={!includeArtifacts} onClick={() => setIncludeArtifacts(false)}>
              业务改动
            </button>
            <button type="button" aria-pressed={includeArtifacts} onClick={() => setIncludeArtifacts(true)}>
              全部改动
            </button>
          </div>
        </div>
      </div>

      {error && (
        <p className="notice warning" role="status">
          {error}
        </p>
      )}
      {!diff && !error && <p className="empty-state">正在读取代码差异…</p>}
      {diff && (
        <>
          <div className="diff-meta-row">
            <div className="inline-actions" style={{ gap: 6 }}>
              <span className="muted" style={{ fontSize: 12 }}>
                提交范围
              </span>
              <CopyChip text={diff.base_commit_sha} display={diff.base_commit_sha.slice(0, 8)} />
              <span className="muted">→</span>
              <CopyChip text={diff.head_sha} display={diff.head_sha.slice(0, 8)} />
            </div>
          </div>
          {!!diff.changed_files.length && (
            <div className="file-chips" aria-label="变更文件">
              {diff.changed_files.map((file) => (
                <span key={file} className="file-chip">
                  {file}
                </span>
              ))}
            </div>
          )}
          <DiffViewer diffText={diff.unified_diff} wrapLines={wrapLines} />
        </>
      )}
    </section>
  );
}

const severityLabel = { Blocker: "阻断", Critical: "严重", Major: "重要", Minor: "轻微" } as const;
const findingStatusLabel = { open: "未关闭", fixed: "已修复", verified: "已复验", waived: "已豁免" } as const;

function severityTone(sev: "Blocker" | "Critical" | "Major" | "Minor", status: string) {
  if (status === "verified" || status === "fixed" || status === "waived") return "good";
  if (sev === "Blocker" || sev === "Critical") return "danger";
  if (sev === "Major") return "warning";
  return "neutral";
}

export function RunFindings({ run, revision, onRefresh }: { run: RunSnapshot; revision: string; onRefresh: () => void }) {
  const [data, setData] = useState<FindingsResponse | null>(null);
  const [reasons, setReasons] = useState<Record<string, string>>({});
  const [sending, setSending] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");

  useEffect(() => {
    const abort = new AbortController();
    api
      .getFindings(run.run_id, abort.signal)
      .then((result) => {
        if (!abort.signal.aborted) {
          setData(result);
          setError("");
        }
      })
      .catch((cause: Error) => {
        if (!abort.signal.aborted) setError(cause.message);
      });
    return () => abort.abort();
  }, [run.run_id, revision, version]);

  const waive = async (id: string) => {
    const reason = reasons[id]?.trim();
    if (!reason || sending) return;
    setError("");
    setMessage("");
    setSending(id);
    try {
      await api.waiveFinding(run.run_id, id, reason);
      setVersion((current) => current + 1);
      setMessage("已豁免 " + id);
      onRefresh();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setSending(null);
    }
  };

  const openCount = data?.findings.filter((f) => f.status === "open").length ?? 0;

  return (
    <section className="artifact-preview" aria-label="审查问题">
      <div className="artifact-doc-header">
        <div className="artifact-doc-title">
          <h3>审查问题</h3>
          {data && <span className="badge">{data.findings.length} 项</span>}
          {data && openCount === 0 && data.findings.length > 0 && (
            <span className="badge good">
              <span className="badge-dot" aria-hidden="true" />
              全部已收敛
            </span>
          )}
        </div>
      </div>

      {error && (
        <p className="notice warning" role="status">
          {error}
        </p>
      )}
      {message && (
        <p role="status" className="notice good">
          {message}
        </p>
      )}
      {!data && !error && <p className="empty-state">正在读取审查结果…</p>}
      {data?.summary && (
        <p className="muted" style={{ marginTop: 10 }}>
          {data.summary}
        </p>
      )}
      {data?.findings.length === 0 && <p className="empty-state">当前没有审查问题。</p>}

      {!!data?.findings.length && (
        <div className="finding-list">
          {data.findings.map((finding) => {
            const loc = `${finding.file}${finding.line ? ":" + finding.line : ""}`;
            const tone = severityTone(finding.severity, finding.status);
            return (
              <article className={`finding-card sev-${finding.severity.toLowerCase()}`} key={finding.id}>
                <div className="section-heading">
                  <h4>{finding.title}</h4>
                  <span className={`badge ${tone}`}>
                    <span className="badge-dot" aria-hidden="true" />
                    {severityLabel[finding.severity]} · {findingStatusLabel[finding.status]}
                  </span>
                </div>
                <div className="inline-actions" style={{ gap: 6 }}>
                  <code className="file-chip">{finding.id}</code>
                  <CopyChip text={loc} />
                  {finding.fixed_in_commit && (
                    <CopyChip
                      text={finding.fixed_in_commit}
                      display={`修复 ${finding.fixed_in_commit.slice(0, 8)}`}
                    />
                  )}
                  {finding.verified_in_round && <span className="badge">复审第 {finding.verified_in_round} 轮</span>}
                </div>
                <p style={{ color: "var(--text-secondary)" }}>{finding.description}</p>
                {finding.suggestion && (
                  <div className="finding-suggestion">
                    <strong>修复建议：</strong>
                    {finding.suggestion}
                  </div>
                )}
                {finding.waiver_reason && (
                  <p className="muted" style={{ fontSize: 12.5 }}>
                    豁免理由：{finding.waiver_reason}
                  </p>
                )}
                {run.hitl_mode === "standard" && finding.severity === "Major" && finding.status === "open" && (
                  <div className="inline-actions" style={{ marginTop: 4 }}>
                    <input
                      value={reasons[finding.id] ?? ""}
                      aria-label={finding.id + "的豁免理由"}
                      placeholder="填写豁免理由"
                      onChange={(event) => setReasons((current) => ({ ...current, [finding.id]: event.target.value }))}
                    />
                    <button
                      type="button"
                      className="secondary"
                      disabled={Boolean(sending) || !reasons[finding.id]?.trim()}
                      onClick={() => waive(finding.id)}
                    >
                      {sending === finding.id ? "正在提交…" : "豁免"}
                    </button>
                  </div>
                )}
              </article>
            );
          })}
        </div>
      )}
    </section>
  );
}
