import { useEffect, useMemo, useState } from "react";
import {
  api,
  type AcceptanceReportData,
  type RunVerificationResponse,
  type TestCaseEvidenceItem,
  type TestReportData,
} from "../api/client";
import { CopyChip } from "../components/CopyChip";
import {
  IconCheckCircle,
  IconClock,
  IconCode,
  IconFileText,
  IconGitBranch,
} from "../components/Icons";
import { ArtifactDocument } from "./ArtifactDocument";
import { formatDuration } from "./model";

const verdictMeta: Record<
  "Verified" | "Failed" | "Unverifiable",
  { label: string; tone: "good" | "danger" | "warning" }
> = {
  Verified: { label: "已核验通过", tone: "good" },
  Failed: { label: "未通过", tone: "danger" },
  Unverifiable: { label: "缺少可核验证据", tone: "warning" },
};

const fixKindLabel: Record<string, string> = {
  "fix-squash": "修复审查问题",
  "testgen-squash": "补齐测试",
  "rework-squash": "返工修正",
  "manual-rescue": "人工修复",
};

const e2eStatusLabel: Record<string, string> = {
  Passed: "通过",
  Failed: "未通过",
  NotApplicable: "未启用",
};

const testStatusMeta: Record<
  TestCaseEvidenceItem["status"],
  { label: string; tone: "good" | "danger" | "warning" | "neutral" }
> = {
  passed: { label: "通过", tone: "good" },
  failed: { label: "失败", tone: "danger" },
  error: { label: "异常", tone: "danger" },
  skipped: { label: "跳过", tone: "warning" },
};

function useRunVerification(runId: string, revision: string) {
  const [data, setData] = useState<RunVerificationResponse | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    const abort = new AbortController();
    setError("");
    api
      .getVerification(runId, abort.signal)
      .then((res) => {
        if (!abort.signal.aborted) setData(res);
      })
      .catch((cause: Error) => {
        if (!abort.signal.aborted) setError(cause.message);
      });
    return () => abort.abort();
  }, [runId, revision]);

  return { data, error };
}

export function RunAcceptanceView({
  runId,
  revision,
  acDescriptions,
  onJumpToTests,
}: {
  runId: string;
  revision: string;
  acDescriptions?: Record<string, string>;
  onJumpToTests?: () => void;
}) {
  const { data, error } = useRunVerification(runId, revision);
  const [rawMode, setRawMode] = useState(false);
  const [expandedCase, setExpandedCase] = useState<Record<string, string | null>>({});

  const caseById = useMemo(() => {
    const map = new Map<string, TestCaseEvidenceItem>();
    for (const c of data?.test_report?.cases ?? []) {
      map.set(c.id, c);
    }
    return map;
  }, [data?.test_report]);

  if (rawMode) {
    return (
      <div className="form-stack">
        <div className="inline-actions" style={{ justifyContent: "flex-end" }}>
          <button
            type="button"
            className="secondary compact"
            onClick={() => setRawMode(false)}
          >
            <IconFileText size={13} />
            <span>返回结构化视图</span>
          </button>
        </div>
        <ArtifactDocument
          runId={runId}
          title="验收报告原文"
          path="verify/acceptance-report.md"
          revision={revision}
          draft={undefined}
          onEdit={() => undefined}
          onSaved={() => undefined}
        />
      </div>
    );
  }

  const acc: AcceptanceReportData | null = data?.acceptance ?? null;

  return (
    <section className="artifact-preview form-stack" aria-label="验收报告">
      <div className="artifact-doc-header">
        <div className="artifact-doc-title">
          <h3>验收报告</h3>
          {acc && (
            <span className={`badge ${acc.passed ? "good" : "danger"}`}>
              {acc.passed ? <IconCheckCircle size={13} /> : <span className="badge-dot" aria-hidden="true" />}
              <span>{acc.passed ? "本仓准出通过" : "本仓未通过"}</span>
            </span>
          )}
        </div>
        <div className="inline-actions">
          <button
            type="button"
            className="secondary compact"
            onClick={() => setRawMode(true)}
          >
            <IconCode size={13} />
            <span>查看原文</span>
          </button>
        </div>
      </div>

      {error && (
        <p className="notice warning" role="status">
          {error}
        </p>
      )}
      {!data && !error && <p className="empty-state">正在读取结构化验收报告…</p>}
      {data && !acc && (
        <ArtifactDocument
          runId={runId}
          title="验收报告"
          path="verify/acceptance-report.md"
          revision={revision}
          draft={undefined}
          onEdit={() => undefined}
          onSaved={() => undefined}
        />
      )}

      {acc && (
        <>
          <div className={`acc-verdict-banner ${acc.passed ? "good" : "danger"}`}>
            <div className="acc-verdict-main">
              <strong>{acc.result_line}</strong>
              <span className="muted">{acc.check_scope_line}</span>
            </div>
            <div className="acc-commit-trail">
              <span className="muted">送验</span>
              <CopyChip
                text={acc.submitted_commit_sha}
                display={acc.submitted_commit_sha.slice(0, 8)}
                label={`复制送验提交 ${acc.submitted_commit_sha}`}
              />
              <span className="muted">→ 受验</span>
              <CopyChip
                text={acc.verified_commit_sha}
                display={acc.verified_commit_sha.slice(0, 8)}
                label={`复制最终受验提交 ${acc.verified_commit_sha}`}
              />
            </div>
          </div>

          {acc.config_guidance && (
            <p className="notice warning" role="status">
              <strong>证据补配提示：</strong>
              {acc.config_guidance}
            </p>
          )}

          {acc.blocking_reasons.length > 0 && (
            <div className="notice danger form-stack" role="alert">
              <strong>阻断原因（{acc.blocking_reasons.length}）</strong>
              <ul style={{ margin: 0, paddingLeft: 18 }}>
                {acc.blocking_reasons.map((reason, idx) => (
                  <li key={idx}>{reason}</li>
                ))}
              </ul>
            </div>
          )}

          {acc.verdicts.length > 0 && (
            <div className="form-stack">
              <div className="section-heading">
                <h4>验收标准核验明细（{acc.verdicts.length} 项）</h4>
                {onJumpToTests && (
                  <button
                    type="button"
                    className="ghost compact"
                    onClick={onJumpToTests}
                  >
                    查看完整测试报告
                  </button>
                )}
              </div>
              <div className="acc-verdict-list">
                {acc.verdicts.map((v) => {
                  const meta = verdictMeta[v.status];
                  const desc = acDescriptions?.[v.ac_id];
                  const activeCaseId = expandedCase[v.ac_id] ?? null;
                  const activeCase = activeCaseId ? caseById.get(activeCaseId) : undefined;
                  return (
                    <article
                      key={v.ac_id}
                      className={`acc-verdict-card tone-${meta.tone}`}
                    >
                      <div className="req-row-head">
                        <div className="inline-actions" style={{ gap: 6 }}>
                          <code className="file-chip">{v.ac_id}</code>
                          <span className="badge">{v.required ? "必选" : "可选"}</span>
                          {desc && <strong className="acc-verdict-desc">{desc}</strong>}
                        </div>
                        <span className={`badge ${meta.tone}`}>
                          <span className="badge-dot" aria-hidden="true" />
                          {meta.label}
                        </span>
                      </div>
                      {v.rationale && <p className="acc-verdict-rationale">{v.rationale}</p>}
                      {v.evidence_case_ids.length > 0 && (
                        <div className="acc-evidence-chips">
                          <span className="muted" style={{ fontSize: 12 }}>
                            关联用例：
                          </span>
                          {v.evidence_case_ids.map((cid) => {
                            const matched = caseById.get(cid);
                            const isSelected = activeCaseId === cid;
                            return (
                              <button
                                key={cid}
                                type="button"
                                className={`acc-case-chip ${isSelected ? "active" : ""}`}
                                onClick={() =>
                                  setExpandedCase((prev) => ({
                                    ...prev,
                                    [v.ac_id]: isSelected ? null : cid,
                                  }))
                                }
                                title={matched ? "点击查看用例详情" : cid}
                              >
                                <code>{cid}</code>
                                {matched && (
                                  <span
                                    className={`acc-case-dot ${testStatusMeta[matched.status].tone}`}
                                  />
                                )}
                              </button>
                            );
                          })}
                        </div>
                      )}
                      {activeCase && (
                        <div className="acc-case-detail">
                          <div className="inline-actions" style={{ gap: 8 }}>
                            <span className={`badge ${testStatusMeta[activeCase.status].tone}`}>
                              {testStatusMeta[activeCase.status].label}
                            </span>
                            <strong>{activeCase.name}</strong>
                            <span className="muted" style={{ fontSize: 12 }}>
                              {activeCase.duration_ms} ms
                            </span>
                          </div>
                          {activeCase.file && (
                            <div className="muted" style={{ fontSize: 12 }}>
                              文件：<code>{activeCase.file}</code>
                            </div>
                          )}
                          {activeCase.assertion_summary && (
                            <p style={{ margin: "4px 0 0", fontSize: 12.5 }}>
                              {activeCase.assertion_summary}
                            </p>
                          )}
                        </div>
                      )}
                    </article>
                  );
                })}
              </div>
            </div>
          )}

          {acc.fix_trail.length > 0 && (
            <div className="form-stack">
              <h4>送验至最终受验修复轨迹（{acc.fix_trail.length} 轮）</h4>
              <ol className="fix-trail-list">
                {acc.fix_trail.map((fx, idx) => (
                  <li key={`${fx.round}-${fx.commit_sha}-${idx}`} className="fix-trail-item">
                    <span className="fix-trail-round">第 {fx.round} 轮</span>
                    <div className="fix-trail-body">
                      <div className="inline-actions" style={{ gap: 8 }}>
                        <strong>{fixKindLabel[fx.kind] ?? fx.kind}</strong>
                        <CopyChip
                          text={fx.commit_sha}
                          display={fx.commit_sha.slice(0, 8)}
                        />
                        {fx.rereview_passed !== null && (
                          <span className={`badge ${fx.rereview_passed ? "good" : "danger"}`}>
                            复审{fx.rereview_passed ? "通过" : "未通过"}
                          </span>
                        )}
                      </div>
                      {fx.finding_ids.length > 0 && (
                        <div className="inline-actions muted" style={{ gap: 6, fontSize: 12 }}>
                          <span>关联问题：</span>
                          {fx.finding_ids.map((fid) => (
                            <code key={fid} className="file-chip">
                              {fid}
                            </code>
                          ))}
                        </div>
                      )}
                    </div>
                  </li>
                ))}
              </ol>
            </div>
          )}
        </>
      )}
    </section>
  );
}

export function RunTestReportView({
  runId,
  revision,
}: {
  runId: string;
  revision: string;
}) {
  const { data, error } = useRunVerification(runId, revision);
  const [rawMode, setRawMode] = useState(false);
  const [statusFilter, setStatusFilter] = useState<"all" | "failed" | "skipped" | "passed">("all");
  const [query, setQuery] = useState("");

  const report: TestReportData | null = data?.test_report ?? null;

  const filteredCases = useMemo(() => {
    if (!report) return [];
    const q = query.trim().toLowerCase();
    const sorted = [...report.cases].sort((a, b) => {
      const rank = (s: TestCaseEvidenceItem["status"]) =>
        s === "failed" || s === "error" ? 0 : s === "skipped" ? 1 : 2;
      return rank(a.status) - rank(b.status);
    });
    return sorted.filter((c) => {
      if (statusFilter === "failed" && c.status !== "failed" && c.status !== "error") return false;
      if (statusFilter === "skipped" && c.status !== "skipped") return false;
      if (statusFilter === "passed" && c.status !== "passed") return false;
      if (
        q &&
        !c.id.toLowerCase().includes(q) &&
        !c.name.toLowerCase().includes(q) &&
        !(c.file ?? "").toLowerCase().includes(q) &&
        !c.assertion_summary.toLowerCase().includes(q)
      ) {
        return false;
      }
      return true;
    });
  }, [report, statusFilter, query]);

  if (rawMode) {
    return (
      <div className="form-stack">
        <div className="inline-actions" style={{ justifyContent: "flex-end" }}>
          <button
            type="button"
            className="secondary compact"
            onClick={() => setRawMode(false)}
          >
            <IconFileText size={13} />
            <span>返回结构化视图</span>
          </button>
        </div>
        <ArtifactDocument
          runId={runId}
          title="测试证据原文"
          path="verify/test-report.md"
          revision={revision}
          draft={undefined}
          onEdit={() => undefined}
          onSaved={() => undefined}
        />
      </div>
    );
  }

  return (
    <section className="artifact-preview form-stack" aria-label="测试证据">
      <div className="artifact-doc-header">
        <div className="artifact-doc-title">
          <h3>测试证据</h3>
          {report && report.parse_mode !== "not_configured" && (
            <span className={`badge ${report.exit_code === 0 ? "good" : "danger"}`}>
              <span className="badge-dot" aria-hidden="true" />
              {report.exit_code === 0
                ? `通过率 ${report.summary.pass_rate}%`
                : `退出码 ${report.exit_code}`}
            </span>
          )}
        </div>
        <div className="inline-actions">
          <button
            type="button"
            className="secondary compact"
            onClick={() => setRawMode(true)}
          >
            <IconCode size={13} />
            <span>查看原文</span>
          </button>
        </div>
      </div>

      {error && (
        <p className="notice warning" role="status">
          {error}
        </p>
      )}
      {!data && !error && <p className="empty-state">正在读取测试报告…</p>}
      {data && !report && (
        <ArtifactDocument
          runId={runId}
          title="测试证据"
          path="verify/test-report.md"
          revision={revision}
          draft={undefined}
          onEdit={() => undefined}
          onSaved={() => undefined}
        />
      )}

      {report && (
        <>
          {report.parse_mode === "not_configured" ? (
            <p className="notice warning">
              未执行自动化测试（未配置 <code>project.test</code> 测试命令）。
            </p>
          ) : (
            <>
              <div className="test-summary-card">
                <div className="test-kpi-grid">
                  <div className="test-kpi">
                    <span className="muted">总计</span>
                    <strong>{report.summary.total}</strong>
                  </div>
                  <div className="test-kpi good">
                    <span className="muted">通过</span>
                    <strong>{report.summary.passed}</strong>
                  </div>
                  <div className={`test-kpi ${report.summary.failed > 0 ? "danger" : ""}`}>
                    <span className="muted">失败</span>
                    <strong>{report.summary.failed}</strong>
                  </div>
                  <div className={`test-kpi ${report.summary.skipped > 0 ? "warning" : ""}`}>
                    <span className="muted">跳过</span>
                    <strong>{report.summary.skipped}</strong>
                  </div>
                  <div className="test-kpi">
                    <span className="muted">耗时</span>
                    <strong>
                      <IconClock size={12} /> {formatDuration(report.duration_ms)}
                    </strong>
                  </div>
                  <div className="test-kpi">
                    <span className="muted">端到端测试</span>
                    <strong>{e2eStatusLabel[report.e2e_status] ?? report.e2e_status}</strong>
                  </div>
                </div>
                {report.summary.total > 0 && (
                  <div className="test-progress-bar" aria-label="测试通过率">
                    <div
                      className="test-progress-pass"
                      style={{
                        width: `${(report.summary.passed / report.summary.total) * 100}%`,
                      }}
                    />
                    <div
                      className="test-progress-fail"
                      style={{
                        width: `${(report.summary.failed / report.summary.total) * 100}%`,
                      }}
                    />
                    <div
                      className="test-progress-skip"
                      style={{
                        width: `${(report.summary.skipped / report.summary.total) * 100}%`,
                      }}
                    />
                  </div>
                )}
                <details className="req-details">
                  <summary>技术执行信息（受验版本与测试命令）</summary>
                  <div className="inline-actions muted" style={{ gap: 10, fontSize: 12, marginTop: 8 }}>
                    <span>
                      <IconGitBranch size={12} /> 受验提交：
                    </span>
                    <CopyChip
                      text={report.verified_commit_sha}
                      display={report.verified_commit_sha.slice(0, 8)}
                    />
                    <span>执行命令：</span>
                    <code className="file-chip">{report.command}</code>
                    <span>报告格式：<code>{report.parse_mode}</code></span>
                  </div>
                </details>
              </div>

              {report.cases.length > 0 && (
                <div className="form-stack">
                  <div className="test-filter-bar">
                    <div className="segmented" role="group" aria-label="按状态筛选用例">
                      <button
                        type="button"
                        aria-pressed={statusFilter === "all"}
                        onClick={() => setStatusFilter("all")}
                      >
                        全部 ({report.cases.length})
                      </button>
                      <button
                        type="button"
                        aria-pressed={statusFilter === "failed"}
                        onClick={() => setStatusFilter("failed")}
                      >
                        失败 ({report.summary.failed})
                      </button>
                      <button
                        type="button"
                        aria-pressed={statusFilter === "skipped"}
                        onClick={() => setStatusFilter("skipped")}
                      >
                        跳过 ({report.summary.skipped})
                      </button>
                      <button
                        type="button"
                        aria-pressed={statusFilter === "passed"}
                        onClick={() => setStatusFilter("passed")}
                      >
                        通过 ({report.summary.passed})
                      </button>
                    </div>
                    <input
                      type="search"
                      className="test-search-input"
                      placeholder="搜索用例名称 / 文件 / 断言…"
                      value={query}
                      onChange={(e) => setQuery(e.target.value)}
                    />
                  </div>

                  <div className="test-case-table-wrap">
                    <table className="test-case-table">
                      <thead>
                        <tr>
                          <th style={{ width: 76 }}>状态</th>
                          <th>用例</th>
                          <th style={{ width: 84 }}>耗时</th>
                          <th>断言摘要</th>
                        </tr>
                      </thead>
                      <tbody>
                        {filteredCases.slice(0, 200).map((c) => {
                          const meta = testStatusMeta[c.status];
                          return (
                            <tr key={c.id} className={`case-row-${c.status}`}>
                              <td>
                                <span className={`badge ${meta.tone}`}>{meta.label}</span>
                              </td>
                              <td>
                                <div className="test-case-name">
                                  <code>{c.id}</code>
                                  {c.file && <span className="muted">{c.file}</span>}
                                </div>
                              </td>
                              <td className="mono muted">{c.duration_ms} ms</td>
                              <td className="muted">{c.assertion_summary || "—"}</td>
                            </tr>
                          );
                        })}
                        {filteredCases.length === 0 && (
                          <tr>
                            <td colSpan={4} className="empty-state">
                              没有匹配的测试用例。
                            </td>
                          </tr>
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {report.redacted_excerpt && (
                <details className="req-details" open={report.exit_code !== 0}>
                  <summary>执行输出日志摘要（脱敏）</summary>
                  <pre className="req-source mono">{report.redacted_excerpt}</pre>
                </details>
              )}
            </>
          )}
        </>
      )}
    </section>
  );
}
