import { useEffect, useState } from "react";
import { apiFetch } from "../api/client";
import { formatDuration, formatTokens, statusInfo, stepName, Tone } from "../run/model";

export type Value = string | string[] | number | null;
export type PublishScope = "project" | "shared";
export type SuggestionScope = "requirement" | "shared" | "repository" | "source";

export type Action = {
  status: "running" | "completed" | "failed";
  revision?: number;
  url?: string;
  error?: string;
};

export type Metric = { label: string; value: string };

export type EvidenceItem = {
  id: string;
  repo_id?: string | null;
  step?: string | null;
  detail: string;
  invocation_id?: string | null;
  event_seq?: number | null;
};

export type ReviewRunInfo = {
  repo_id: string;
  run_id?: string | null;
  project_id?: string | null;
  run_revision?: string | null;
  status: string;
  source_revision?: string | null;
  metrics: Metric[];
};

export type RoleBreakdown = {
  role: string;
  label: string;
  calls: number;
  duration_ms: number;
  tokens: number;
};

export type BottleneckItem = {
  title: string;
  repo_id?: string | null;
  impact?: string;
  cause?: string;
};

export type TimingSummary = {
  ai_duration_ms?: number;
  wall_sec?: number;
  human_wait_sec?: number;
  rework_duration_ms?: number;
  rollbacks?: number;
  escalations?: number;
  retries?: number;
  total_tokens?: number;
  total_calls?: number;
};

export type ReviewHealth = "smooth" | "optimizable" | "needs_attention";

export type Suggestion = {
  id: string;
  kind: "configuration" | "code";
  scope: SuggestionScope;
  repo_ids: string[];
  basis_repo_id?: string | null;
  title: string;
  rationale: string;
  expected_impact?: string;
  verification: string;
  evidence_ids: string[];
  target?: string | null;
  before: Value;
  after: Value;
  proposed_fix?: string | null;
};

export type ReviewReport = {
  id: string;
  subject: { kind: "requirement" | "run"; id: string };
  runs: ReviewRunInfo[];
  state: "running" | "completed" | "failed";
  health?: ReviewHealth | null;
  conclusion?: string | null;
  highlights?: string[];
  bottlenecks?: BottleneckItem[];
  role_breakdown?: RoleBreakdown[];
  timing_summary?: TimingSummary;
  created_at: string;
  source_revisions: string[];
  metrics: Metric[];
  evidence: EvidenceItem[];
  evidence_ids: string[];
  repo_findings: Record<string, string>;
  cross_repo_findings: string[];
  suggestions: Suggestion[];
  error?: string | null;
  previous_requirement_id?: string | null;
};

const HEALTH_META: Record<ReviewHealth, { label: string; tone: Tone }> = {
  smooth: { label: "执行顺畅", tone: "good" },
  optimizable: { label: "存在可优化点", tone: "warning" },
  needs_attention: { label: "返工较多 · 建议优化", tone: "danger" },
};

export type ReviewList = {
  reviews: ReviewReport[];
  actions: Record<string, Action>;
  source_repo: string;
};

export type Preview = {
  target: string;
  before: Value;
  after: Value;
  token: string;
  project_overrides: string[];
  project_labels?: Record<string, string>;
  override_values: Record<string, Value>;
  synchronize: string[];
  recommended_synchronize?: string[];
};

export type Version = {
  revision: number;
  scope: string;
  value: string | null;
  created_at: string;
};

const SCOPE_GROUPS: { key: SuggestionScope; label: string }[] = [
  { key: "requirement", label: "需求流程" },
  { key: "shared", label: "共享配置" },
  { key: "repository", label: "单仓配置" },
  { key: "source", label: "源码缺陷" },
];

const send = <T,>(url: string, body?: unknown) =>
  apiFetch<T>(url, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

function renderValue(value: Value) {
  if (Array.isArray(value)) return value.length ? value.map((rule) => "• " + rule).join("\n") : "空规则列表";
  return value === null ? "未设置" : String(value);
}

function formatEvidenceId(id: string) {
  const idx = id.indexOf(":");
  if (idx <= 0) return { prefix: "", rest: id };
  const prefix = id.slice(0, idx);
  if (prefix === "req" || prefix === "int" || prefix === "dep" || prefix === "repo") {
    return { prefix: "", rest: id };
  }
  return { prefix, rest: id.slice(idx + 1) };
}

function metricOf(metrics: Metric[], label: string): string {
  return metrics.find((m) => m.label === label)?.value ?? "-";
}

export function ConfigurationDiff({ before, after }: { before: Value; after: Value }) {
  return (
    <div className="review-diff">
      <div><strong>修改前</strong><pre>{renderValue(before)}</pre></div>
      <div><strong>修改后</strong><pre>{renderValue(after)}</pre></div>
    </div>
  );
}

export function SuggestionCard({
  item,
  report,
  url,
  data,
  refresh,
}: {
  item: Suggestion;
  report: ReviewReport;
  url: string;
  data: ReviewList;
  refresh: () => Promise<void>;
}) {
  const sharedOnly =
    item.scope === "shared" ||
    (item.scope === "requirement" && report.runs.length > 1);
  const repoOnly =
    report.subject.kind === "requirement" && item.scope === "repository";
  const targetRepoLabel =
    item.basis_repo_id && item.basis_repo_id !== "default"
      ? item.basis_repo_id
      : item.repo_ids.length === 1 && item.repo_ids[0] !== "default"
        ? item.repo_ids[0]
        : "";
  const projectScopeLabel = targetRepoLabel ? `仓库：${targetRepoLabel}` : "当前项目";
  const defaultScope: PublishScope =
    sharedOnly || item.scope === "requirement" ? "shared" : "project";

  const [scope, setScope] = useState<PublishScope>(defaultScope);
  const [syncAll, setSyncAll] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [overrides, setOverrides] = useState<string[]>([]);
  const [overrideLabels, setOverrideLabels] = useState<Record<string, string>>({});
  const [recommendedSync, setRecommendedSync] = useState<string[]>([]);
  const [preview, setPreview] = useState<Preview>();
  const labelFor = (id: string) => overrideLabels[id] || preview?.project_labels?.[id] || id;
  const [versions, setVersions] = useState<Version[]>();
  const [restore, setRestore] = useState<{ revision: number; scope: PublishScope; preview: Preview }>();
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const action = (kind: string) => data.actions[[report.id, item.id, kind].join("/")];
  const pr = action("pr");
  const published = action(scope);

  const execute = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError("");
    try {
      await fn();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const options = {
    scope,
    synchronize_all: scope === "shared" && syncAll,
    synchronize: scope === "shared" && !syncAll ? selected : [],
  };

  const prepareRestore = (revision: number, restoreScope: PublishScope) =>
    void execute(async () => {
      setRestore(undefined);
      const next = await send<Preview>(url + "/restore", { revision, scope: restoreScope });
      setRestore({ revision, scope: restoreScope, preview: next });
    });

  return (
    <article className="finding-card">
      <div className="section-heading">
        <h4>{item.title}</h4>
        {item.repo_ids.length > 0 && !(item.repo_ids.length === 1 && item.repo_ids[0] === "default") && (
          <div className="file-chips">
            {item.repo_ids.map((repoId) => (
              <span key={repoId} className="file-chip">{repoId}</span>
            ))}
          </div>
        )}
      </div>
      <p>{item.rationale}</p>
      {item.expected_impact && (
        <p className="retro-impact-line">
          <span className="badge good">预期收益</span> {item.expected_impact}
        </p>
      )}
      <p><strong>验证方式</strong> {item.verification}</p>
      <p className="muted">
        证据{" "}
        {item.evidence_ids.map((id) => {
          const parsed = formatEvidenceId(id);
          return (
            <a
              key={id}
              href={"#" + report.id + "-" + id}
              onClick={() => {
                const fact = document.getElementById(report.id + "-" + id);
                const details = fact?.closest("details");
                if (details) details.open = true;
              }}
            >
              {parsed.prefix && <span className="file-chip">{parsed.prefix}</span>}{" "}
              {parsed.rest}{" "}
            </a>
          );
        })}
      </p>
      {item.kind === "code" ? (
        <>
          <p>{item.proposed_fix}</p>
          <p className="muted">目标仓库 {data.source_repo}</p>
          {pr?.url ? (
            <a href={pr.url} target="_blank" rel="noreferrer">查看草稿 PR</a>
          ) : (
            <button
              type="button"
              className="secondary compact"
              disabled={busy || pr?.status === "running"}
              onClick={() =>
                void execute(async () => {
                  await send(url + "/pull-request");
                  await refresh();
                })
              }
            >
              {pr?.status === "running"
                ? "正在准备草稿 PR…"
                : pr?.status === "failed"
                  ? "重试创建草稿 PR"
                  : "创建草稿 PR"}
            </button>
          )}
          {pr?.error && <p role="alert" className="notice danger">{pr.error}</p>}
        </>
      ) : (
        <>
          <details className="req-details">
            <summary>
              查看配置改动对比 · <code>{item.target}</code>
            </summary>
            <ConfigurationDiff before={item.before} after={item.after} />
          </details>
          <div className="inline-actions">
            {repoOnly ? (
              <span className="field-hint">
                发布范围 <span className="file-chip">{projectScopeLabel}</span>
              </span>
            ) : (
              <label>
                发布范围{" "}
                <select
                  value={scope}
                  disabled={sharedOnly}
                  onChange={(event) => {
                    setScope(event.target.value as PublishScope);
                    setPreview(undefined);
                    setSyncAll(false);
                    setSelected([]);
                  }}
                >
                  {!sharedOnly && <option value="project">{projectScopeLabel}</option>}
                  <option value="shared">共享默认</option>
                </select>
              </label>
            )}
            {!published && (
              <button
                type="button"
                className="secondary compact"
                disabled={busy}
                onClick={() =>
                  void execute(async () => {
                    setPreview(undefined);
                    const next = await send<Preview>(url + "/preview", options);
                    setOverrides(next.project_overrides);
                    setOverrideLabels(next.project_labels ?? {});
                    setRecommendedSync(next.recommended_synchronize ?? []);
                    setPreview(next);
                  })
                }
              >
                预览发布
              </button>
            )}
            <button
              type="button"
              className="secondary compact"
              disabled={busy}
              onClick={() =>
                void execute(async () => setVersions(await apiFetch<Version[]>(url + "/versions")))
              }
            >
              查看版本
            </button>
            {published?.revision && <span role="status">已发布版本 {published.revision}</span>}
          </div>
          {scope === "shared" && overrides.length > 0 && !published && (
            <fieldset>
              <legend>同步已有项目配置</legend>
              <label>
                <input
                  type="checkbox"
                  checked={syncAll}
                  onChange={(event) => {
                    setSyncAll(event.target.checked);
                    setPreview(undefined);
                  }}
                />{" "}
                全部项目
              </label>
              {overrides.map((id) => (
                <label key={id} className="review-project">
                  <input
                    type="checkbox"
                    disabled={syncAll}
                    checked={syncAll || selected.includes(id)}
                    onChange={(event) => {
                      setSelected(
                        event.target.checked
                          ? [...selected, id]
                          : selected.filter((entry) => entry !== id),
                      );
                      setPreview(undefined);
                    }}
                  />{" "}
                  <span title={id}>{labelFor(id)}</span>
                  {recommendedSync.includes(id) && (
                    <>{" "}<span className="managed-source-tag review">建议同步</span></>
                  )}
                </label>
              ))}
            </fieldset>
          )}
          {preview && !published && (
            <section className="finding-card" aria-label="发布预览">
              <strong>{scope === "shared" ? "共享默认值" : projectScopeLabel} · 发布预览</strong>
              <ConfigurationDiff before={preview.before} after={preview.after} />
              {scope === "shared" && (
                <p>
                  继承共享配置的项目将使用新版。
                  {preview.synchronize.length > 0
                    ? "将同步 " + preview.synchronize.map(labelFor).join("、") + " 在此目标上的覆盖配置。"
                    : "已有项目覆盖继续生效。"}
                </p>
              )}
              {preview.synchronize.map((id) => (
                <div key={id}>
                  <code title={id}>{labelFor(id)}</code>
                  <ConfigurationDiff before={preview.override_values[id]} after={preview.after} />
                </div>
              ))}
              <button
                type="button"
                className="primary compact"
                disabled={busy}
                onClick={() =>
                  void execute(async () => {
                    await send(url + "/publish", { ...options, token: preview.token });
                    setPreview(undefined);
                    setVersions(undefined);
                    await refresh();
                  })
                }
              >
                确认发布
              </button>
            </section>
          )}
          {versions && (
            <ul>
              {versions.map((version) => (
                <li key={version.revision}>
                  版本 {version.revision} · {version.scope === "shared" ? "共享默认" : "当前项目"}
                  <pre>
                    {version.value === null || version.value.includes('{"follow_shared": true}')
                      ? "继承共享默认"
                      : renderValue(JSON.parse(version.value) as Value)}
                  </pre>
                  {!versions.some(
                    (other) => other.scope === version.scope && other.revision > version.revision,
                  ) ? (
                    <button
                      type="button"
                      className="secondary compact"
                      disabled={busy}
                      onClick={() =>
                        prepareRestore(0, version.scope === "shared" ? "shared" : "project")
                      }
                    >
                      {version.scope === "shared" ? "恢复共享基线" : "移除项目覆盖"}
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="secondary compact"
                      disabled={busy}
                      onClick={() =>
                        prepareRestore(
                          version.revision,
                          version.scope === "shared" ? "shared" : "project",
                        )
                      }
                    >
                      预览恢复此版本
                    </button>
                  )}
                </li>
              ))}
              {versions.length === 0 && <li>暂无发布记录</li>}
            </ul>
          )}
        </>
      )}
      {restore && (
        <section className="finding-card" aria-label="恢复预览">
          <strong>恢复预览 · {restore.scope === "shared" ? "共享默认" : projectScopeLabel}</strong>
          <ConfigurationDiff before={restore.preview.before} after={restore.preview.after} />
          <button
            type="button"
            className="primary compact"
            disabled={busy}
            onClick={() =>
              void execute(async () => {
                const result = await send<Action>(url + "/restore", {
                  revision: restore.revision,
                  scope: restore.scope,
                  token: restore.preview.token,
                });
                setRestore(undefined);
                setMessage("已恢复，新版本 " + result.revision);
                setVersions(await apiFetch<Version[]>(url + "/versions"));
              })
            }
          >
            确认恢复
          </button>
        </section>
      )}
      {message && <p role="status">{message}</p>}
      {error && <p role="alert" className="notice danger">{error}</p>}
    </article>
  );
}

export function ReviewPanel({
  baseUrl,
  title = "运行复盘",
  startLabel = "评测本次运行",
  canStart,
  startHint = "",
  isStale,
  configurationVersions,
  onSelectRepo,
  showRepoBreakdown = false,
  groupByScope = false,
}: {
  baseUrl: string;
  title?: string;
  startLabel?: string;
  canStart: boolean;
  startHint?: string;
  isStale?: (report: ReviewReport) => boolean;
  configurationVersions?: Record<string, number>;
  onSelectRepo?: (repoId: string) => void;
  showRepoBreakdown?: boolean;
  groupByScope?: boolean;
}) {
  const [data, setData] = useState<ReviewList>();
  const [chosen, setChosen] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const refresh = async () => setData(await apiFetch<ReviewList>(baseUrl));
  const report = data?.reviews.find((item) => item.id === chosen) ?? data?.reviews[0];
  const running =
    data?.reviews[0]?.state === "running" ||
    Object.values(data?.actions ?? {}).some((item) => item.status === "running");

  useEffect(() => {
    const abort = new AbortController();
    apiFetch<ReviewList>(baseUrl, { signal: abort.signal })
      .then(setData)
      .catch((cause: Error) => {
        if (!abort.signal.aborted) setError(cause.message);
      });
    return () => abort.abort();
  }, [baseUrl]);

  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => {
      void apiFetch<ReviewList>(baseUrl)
        .then(setData)
        .catch((cause: Error) => setError(cause.message));
    }, 1800);
    return () => window.clearInterval(timer);
  }, [baseUrl, running]);

  async function start() {
    setBusy(true);
    setError("");
    try {
      const created = await send<ReviewReport>(baseUrl);
      setChosen(created.id);
      await refresh();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const visibleEvidence =
    report?.evidence.filter(
      (entry) =>
        report.evidence_ids.includes(entry.id) ||
        report.suggestions.some((item) => item.evidence_ids.includes(entry.id)),
    ) ?? [];

  const stale = report && isStale ? isStale(report) : false;

  return (
    <section className="panel artifact-preview run-review" aria-label={title}>
      <div className="section-heading">
        <h3>{title}</h3>
        <div className="inline-actions">
          {!canStart && startHint && <span className="muted">{startHint}</span>}
          <button
            type="button"
            className="secondary compact"
            disabled={busy || !canStart || data?.reviews[0]?.state === "running"}
            onClick={() => void start()}
          >
            {data?.reviews[0]?.state === "running"
              ? "正在评测…"
              : report
                ? "重新评测"
                : startLabel}
          </button>
        </div>
      </div>
      {error && <p role="alert" className="notice danger">{error}</p>}
      {configurationVersions && Object.keys(configurationVersions).length > 0 && (
        <details>
          <summary>本次使用的配置版本</summary>
          <ul>
            {Object.entries(configurationVersions).map(([key, version]) => (
              <li key={key}>
                <code>{key}</code> · 版本 {version}
              </li>
            ))}
          </ul>
        </details>
      )}
      {data && data.reviews.length > 1 && (
        <label>
          评测记录{" "}
          <select value={report?.id ?? ""} onChange={(event) => setChosen(event.target.value)}>
            {data.reviews.map((item) => (
              <option key={item.id} value={item.id}>
                {new Date(item.created_at).toLocaleString()}
              </option>
            ))}
          </select>
        </label>
      )}
      {report && data && (
        <div className="retro-body form-stack">
          {/* Health & Conclusion Banner */}
          <div className={`retro-hero-card tone-${report.health ? HEALTH_META[report.health].tone : "neutral"}`}>
            <div className="inline-actions" style={{ gap: 8 }}>
              {report.health && (
                <span className={`badge ${HEALTH_META[report.health].tone}`}>
                  <span className="badge-dot" aria-hidden="true" />
                  {HEALTH_META[report.health].label}
                </span>
              )}
              {report.state === "running" && (
                <span className="badge active">
                  <span className="badge-dot" aria-hidden="true" />
                  正在分析本次执行效能…
                </span>
              )}
            </div>
            {report.conclusion && <p className="retro-conclusion">{report.conclusion}</p>}
            {report.error && <p role="alert" className="notice danger">{report.error}</p>}
          </div>

          {stale && <p className="notice warning">此报告对应较早的运行状态，请重新评测。</p>}

          {/* Structured 4-KPI Efficiency Summary (when timing_summary exists) */}
          {report.timing_summary && Object.keys(report.timing_summary).length > 0 ? (
            <div className="acc-kpi-row">
              <div className="acc-kpi-tile">
                <span className="muted">AI 实际执行耗时</span>
                <strong>{formatDuration(report.timing_summary.ai_duration_ms ?? 0)}</strong>
                <small className="muted">共 {report.timing_summary.total_calls ?? 0} 次调用</small>
              </div>
              <div className="acc-kpi-tile">
                <span className="muted">人工审批与等待</span>
                <strong>{formatDuration((report.timing_summary.human_wait_sec ?? 0) * 1000)}</strong>
                <small className="muted">
                  总跨度 {formatDuration((report.timing_summary.wall_sec ?? 0) * 1000)}
                </small>
              </div>
              <div className="acc-kpi-tile">
                <span className="muted">返工与门禁拦截</span>
                <strong>
                  {(report.timing_summary.rollbacks ?? 0) + (report.timing_summary.retries ?? 0)} 次
                </strong>
                <small className="muted">
                  打回 {report.timing_summary.rollbacks ?? 0} 轮 · 拦截 {report.timing_summary.escalations ?? 0} 次
                  {(report.timing_summary.rework_duration_ms ?? 0) > 0
                    ? ` · 额外 ${formatDuration(report.timing_summary.rework_duration_ms ?? 0)}`
                    : ""}
                </small>
              </div>
              <div className="acc-kpi-tile">
                <span className="muted">模型总用量</span>
                <strong>{formatTokens(report.timing_summary.total_tokens ?? 0)}</strong>
                <small className="muted">累计输入与输出</small>
              </div>
            </div>
          ) : (
            <div className="file-chips">
              {report.metrics.map((item) => (
                <span key={item.label} className="file-chip">
                  {item.label} {item.value}
                </span>
              ))}
            </div>
          )}

          {/* Role Duration & Usage Breakdown Bars */}
          {report.role_breakdown && report.role_breakdown.length > 0 && (() => {
            const totalRoleMs = Math.max(
              1,
              report.role_breakdown.reduce((sum, item) => sum + item.duration_ms, 0),
            );
            return (
              <div className="retro-section form-stack">
                <h4>各环节耗时分布</h4>
                <div className="retro-role-bars">
                  {report.role_breakdown.map((rb) => {
                    const pct = Math.max(2, Math.round((rb.duration_ms / totalRoleMs) * 100));
                    return (
                      <div key={rb.role} className="retro-role-row">
                        <div className="retro-role-meta">
                          <strong>{rb.label}</strong>
                          <span className="muted">
                            {formatDuration(rb.duration_ms)}（{pct}%）· {rb.calls} 次 · 用量 {formatTokens(rb.tokens)}
                          </span>
                        </div>
                        <div className="retro-bar-track">
                          <div className="retro-bar-fill" style={{ width: `${pct}%` }} />
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            );
          })()}

          {/* Bottlenecks (Most important actionable insights) */}
          {report.bottlenecks && report.bottlenecks.length > 0 && (
            <div className="retro-section form-stack">
              <h4>主要卡点与返工回放（{report.bottlenecks.length}）</h4>
              <div className="retro-bottleneck-list">
                {report.bottlenecks.map((b, idx) => (
                  <article key={idx} className="retro-bottleneck-card">
                    <div className="req-row-head">
                      <div className="inline-actions" style={{ gap: 6 }}>
                        <strong>{b.title}</strong>
                        {b.repo_id && (
                          onSelectRepo ? (
                            <button
                              type="button"
                              className="file-chip diff-file-nav-btn"
                              onClick={() => onSelectRepo(b.repo_id!)}
                            >
                              {b.repo_id}
                            </button>
                          ) : (
                            <span className="file-chip">{b.repo_id}</span>
                          )
                        )}
                      </div>
                      {b.impact && <span className="badge warning">{b.impact}</span>}
                    </div>
                    {b.cause && <p className="muted" style={{ margin: "6px 0 0", fontSize: 13 }}>{b.cause}</p>}
                  </article>
                ))}
              </div>
            </div>
          )}

          {/* Highlights */}
          {report.highlights && report.highlights.length > 0 && (
            <div className="retro-section form-stack">
              <h4>执行亮点</h4>
              <ul className="retro-highlight-list">
                {report.highlights.map((h, idx) => (
                  <li key={idx}>{h}</li>
                ))}
              </ul>
            </div>
          )}

          {showRepoBreakdown && report.runs.length > 0 && (
            <div className="review-repo-table">
              <table>
                <thead>
                  <tr>
                    <th>仓库</th>
                    <th>状态</th>
                    <th>返工/重试</th>
                    <th>执行耗时</th>
                    <th>模型用量</th>
                    <th>结论摘要</th>
                  </tr>
                </thead>
                <tbody>
                  {report.runs.map((runItem) => {
                    const st = statusInfo(runItem.status);
                    return (
                      <tr key={runItem.repo_id}>
                        <td>
                          {onSelectRepo ? (
                            <button
                              type="button"
                              className="ghost compact"
                              onClick={() => onSelectRepo(runItem.repo_id)}
                            >
                              {runItem.repo_id}
                            </button>
                          ) : (
                            <strong>{runItem.repo_id}</strong>
                          )}
                        </td>
                        <td>
                          <span className={`badge ${st.tone}`}>{st.label}</span>
                        </td>
                        <td>{metricOf(runItem.metrics, "重试或返工")}</td>
                        <td>{metricOf(runItem.metrics, "累计调用耗时")}</td>
                        <td>{metricOf(runItem.metrics, "Token")}</td>
                        <td>{report.repo_findings[runItem.repo_id] ?? "—"}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}

          {report.cross_repo_findings.length > 0 && (
            <div className="finding-card">
              <h4>跨仓协作观察</h4>
              <ul>
                {report.cross_repo_findings.map((finding, idx) => (
                  <li key={idx}>{finding}</li>
                ))}
              </ul>
            </div>
          )}

          {report.state === "completed" && report.suggestions.length === 0 && (
            <p className="muted">本次没有需要立即修改的配置或源码建议。</p>
          )}

          {groupByScope
            ? SCOPE_GROUPS.map((group) => {
                const items = report.suggestions.filter((s) => s.scope === group.key);
                if (items.length === 0) return null;
                return (
                  <div key={group.key} className="review-scope-group">
                    <h4>{group.label}</h4>
                    {items.map((item) => (
                      <SuggestionCard
                        key={item.id}
                        item={item}
                        report={report}
                        data={data}
                        refresh={refresh}
                        url={[baseUrl, report.id, "suggestions", item.id].join("/")}
                      />
                    ))}
                  </div>
                );
              })
            : report.suggestions.map((item) => (
                <SuggestionCard
                  key={item.id}
                  item={item}
                  report={report}
                  data={data}
                  refresh={refresh}
                  url={[baseUrl, report.id, "suggestions", item.id].join("/")}
                />
              ))}

          <details className="req-details">
            <summary>查看底层运行证据（{visibleEvidence.length || Math.min(12, report.evidence.length)} 条）</summary>
            <ul>
              {(visibleEvidence.length ? visibleEvidence : report.evidence.slice(0, 12)).map(
                (entry) => (
                  <li key={entry.id} id={report.id + "-" + entry.id}>
                    {entry.repo_id && entry.repo_id !== "default" && (
                      <span className="file-chip">{entry.repo_id}</span>
                    )}{" "}
                    {entry.step && <strong>{stepName(entry.step)} · </strong>}
                    {entry.detail}
                    {entry.event_seq && <span className="muted"> · 事件 #{entry.event_seq}</span>}
                  </li>
                ),
              )}
            </ul>
          </details>
        </div>
      )}
    </section>
  );
}
