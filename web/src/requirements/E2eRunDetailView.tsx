import { useEffect, useMemo, useState } from "react";
import {
  requirementsApi,
  type E2eArtifactItem,
  type E2eCaseResult,
  type E2eRunDetailResponse,
  type E2eRunStatus,
  type E2eRunSummary,
} from "../api/requirements";
import { formatDateTime, type Tone } from "../run/model";

const runStatusMeta: Record<E2eRunStatus, { label: string; tone: Tone }> = {
  queued: { label: "排队中", tone: "active" },
  running: { label: "运行中", tone: "active" },
  passed: { label: "通过", tone: "good" },
  failed: { label: "未通过", tone: "danger" },
  error: { label: "执行异常", tone: "danger" },
  canceled: { label: "已取消", tone: "warning" },
  timed_out: { label: "执行超时", tone: "danger" },
  interrupted: { label: "执行中断", tone: "danger" },
};

const caseStatusMeta: Record<E2eCaseResult["status"], { label: string; tone: Tone; order: number }> = {
  failed: { label: "失败", tone: "danger", order: 0 },
  error: { label: "异常", tone: "danger", order: 1 },
  skipped: { label: "跳过", tone: "neutral", order: 2 },
  passed: { label: "通过", tone: "good", order: 3 },
};

const scopeLabelMap: Record<string, string> = {
  req: "本需求用例",
  p0: "P0 核心回归",
  all: "全量用例",
};

const ARTIFACT_LABELS: Record<string, string> = {
  "report.html": "完整 HTML 报告",
  "dev-server.log": "前端启动日志",
  "npm-install.log": "依赖安装日志",
  "runner.stderr.log": "执行器错误日志",
  "runner.stdout.log": "执行器输出日志",
  "summary.json": "结果摘要 (JSON)",
  "manifest.json": "验收清单 (JSON)",
};

export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "0s";
  if (ms < 1000) return `${ms}ms`;
  const sec = ms / 1000;
  return sec < 60 ? `${sec.toFixed(1)}s` : `${Math.floor(sec / 60)}m ${Math.round(sec % 60)}s`;
}

function humanArtifactLabel(art: E2eArtifactItem): string {
  return ARTIFACT_LABELS[art.name] ?? art.name;
}

function splitErrorHeadline(raw: string): { headline: string; rest: string } {
  const lines = raw
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);
  if (lines.length === 0) return { headline: "", rest: "" };
  return {
    headline: lines[0],
    rest: lines.slice(1).join("\n"),
  };
}

function pickFailureLogArtifact(
  run: E2eRunSummary,
  artifacts: E2eArtifactItem[],
): E2eArtifactItem | null {
  const err = (run.error_message || "").toLowerCase();
  const byName = (name: string) => artifacts.find((a) => a.name === name) ?? null;
  if (err.includes("npm") && byName("npm-install.log")) return byName("npm-install.log");
  if ((err.includes("dev server") || err.includes("dev-server") || err.includes("ready")) && byName("dev-server.log")) {
    return byName("dev-server.log");
  }
  return byName("runner.stderr.log") ?? byName("dev-server.log") ?? byName("npm-install.log");
}

function CaseCard({
  requirementId,
  runId,
  item,
  artifacts,
  artifactPaths,
  onPreviewImage,
}: {
  requirementId: string;
  runId: string;
  item: E2eCaseResult;
  artifacts: E2eArtifactItem[];
  artifactPaths: Set<string>;
  onPreviewImage: (url: string, title: string) => void;
}) {
  const meta = caseStatusMeta[item.status] ?? { label: item.status, tone: "neutral" as Tone, order: 4 };
  const isFailure = item.status === "failed" || item.status === "error";
  const [expanded, setExpanded] = useState(isFailure);

  const cleanShot = item.screenshot_path?.replace(/^\/+/, "") ?? "";
  const cleanVideo = item.video_path?.replace(/^\/+/, "") ?? "";
  const screenshotUrl =
    cleanShot && (artifacts.length === 0 || artifactPaths.has(cleanShot))
      ? requirementsApi.e2eArtifactUrl(requirementId, runId, cleanShot)
      : "";
  const videoUrl =
    item.video_status === "playable" &&
    cleanVideo &&
    (artifacts.length === 0 || artifactPaths.has(cleanVideo))
      ? requirementsApi.e2eArtifactUrl(requirementId, runId, cleanVideo)
      : "";

  const hasDetail = Boolean(item.error_summary || item.failed_requests.length > 0 || screenshotUrl || videoUrl);
  const { headline, rest } = item.error_summary
    ? splitErrorHeadline(item.error_summary)
    : { headline: "", rest: "" };

  return (
    <div className={`e2e-case-card is-${meta.tone}`}>
      <div
        className="e2e-case-head"
        onClick={() => {
          if (hasDetail) setExpanded((v) => !v);
        }}
        style={{ cursor: hasDetail ? "pointer" : "default" }}
      >
        <div className="e2e-case-title-wrap">
          <span className={`pill ${meta.tone}`}>{meta.label}</span>
          <strong className="e2e-case-name">{item.name || item.case_id}</strong>
          {item.name && <code className="e2e-case-id">{item.case_id}</code>}
        </div>
        <div className="e2e-case-meta">
          <span className="muted">{formatDuration(item.duration_ms)}</span>
          {hasDetail && (
            <button
              type="button"
              className="button ghost e2e-mini-btn"
              onClick={(e) => {
                e.stopPropagation();
                setExpanded((v) => !v);
              }}
            >
              {expanded ? "收起" : "展开"}
            </button>
          )}
        </div>
      </div>

      {expanded && hasDetail && (
        <div className="e2e-case-body">
          {headline && (
            <div className="e2e-error-box">
              <div className="e2e-error-headline">{headline}</div>
              {rest && (
                <details className="e2e-stack-details">
                  <summary>查看完整报错信息</summary>
                  <pre className="e2e-log-pre">{rest}</pre>
                </details>
              )}
            </div>
          )}

          {item.failed_requests.length > 0 && (
            <div className="e2e-failed-reqs">
              <div className="e2e-sub-label">失败接口（{item.failed_requests.length}）</div>
              <div className="e2e-req-list">
                {item.failed_requests.slice(0, 6).map((req, idx) => (
                  <div key={`${req.method}-${req.url}-${idx}`} className="e2e-req-row">
                    <span className="pill danger">HTTP {req.status ?? "ERR"}</span>
                    <code>
                      {req.method} {req.url}
                    </code>
                    {req.trace_id && <span className="muted">trace: {req.trace_id}</span>}
                  </div>
                ))}
              </div>
            </div>
          )}

          {(screenshotUrl || videoUrl) && (
            <div className="e2e-media-grid">
              {screenshotUrl && (
                <div className="e2e-media-item">
                  <div className="e2e-media-header">
                    <span className="e2e-sub-label">失败瞬间截图</span>
                    <a href={screenshotUrl} target="_blank" rel="noopener noreferrer" className="field-hint">
                      新窗口打开
                    </a>
                  </div>
                  <button
                    type="button"
                    className="e2e-shot-btn"
                    onClick={() => onPreviewImage(screenshotUrl, item.name || item.case_id)}
                  >
                    <img src={screenshotUrl} alt={`${item.name || item.case_id} 失败截图`} loading="lazy" />
                  </button>
                </div>
              )}

              {videoUrl && (
                <div className="e2e-media-item">
                  <div className="e2e-media-header">
                    <span className="e2e-sub-label">执行录屏</span>
                    <a href={videoUrl} target="_blank" rel="noopener noreferrer" className="field-hint">
                      新窗口打开
                    </a>
                  </div>
                  <video
                    className="e2e-video-player"
                    src={videoUrl}
                    controls
                    preload="metadata"
                  />
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function E2eRunDetailView({
  requirementId,
  run,
  isStaleFormal,
  busyKey,
  onCancel,
  onConfirmEnv,
  onSubmitFeedback,
}: {
  requirementId: string;
  run: E2eRunSummary;
  isStaleFormal: boolean;
  busyKey: string;
  onCancel: (runId: string) => void;
  onConfirmEnv: (runId: string) => void;
  onSubmitFeedback: (runId: string) => void;
}) {
  const [detailRes, setDetailRes] = useState<E2eRunDetailResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [logSnippet, setLogSnippet] = useState<{ label: string; text: string } | null>(null);
  const [lightbox, setLightbox] = useState<{ url: string; title: string } | null>(null);

  const isRunning = run.status === "queued" || run.status === "running";
  const isFailed =
    run.status === "failed" ||
    run.status === "error" ||
    run.status === "timed_out" ||
    run.status === "interrupted";
  const canConfirmEnv =
    !isRunning && run.purpose === "acceptance" && !run.environment_confirmed && !isStaleFormal;
  const canSubmitFeedback = isFailed && !run.feedback_id && !isStaleFormal;

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    setLogSnippet(null);
    requirementsApi
      .e2eRunDetail(requirementId, run.e2e_run_id, controller.signal)
      .then((res) => setDetailRes(res))
      .catch((cause) => {
        if ((cause as Error).name !== "AbortError") {
          setError((cause as Error).message);
        }
      })
      .finally(() => setLoading(false));
    return () => controller.abort();
  }, [requirementId, run.e2e_run_id, run.status, run.finished_at]);

  const cases = detailRes?.detail?.cases ?? [];
  const artifacts = detailRes?.artifacts ?? [];
  const artifactPaths = useMemo(() => new Set(artifacts.map((a) => a.path)), [artifacts]);

  // If the run failed before any cases ran, automatically fetch the tail of the relevant log
  useEffect(() => {
    if (loading || !isFailed || cases.length > 0 || artifacts.length === 0) return;
    const logArt = pickFailureLogArtifact(run, artifacts);
    if (!logArt) return;
    const controller = new AbortController();
    fetch(requirementsApi.e2eArtifactUrl(requirementId, run.e2e_run_id, logArt.path), {
      signal: controller.signal,
    })
      .then((r) => (r.ok ? r.text() : ""))
      .then((text) => {
        const trimmed = text.trim();
        if (!trimmed) return;
        const lines = trimmed.split(/\r?\n/);
        const tail = lines.slice(-25).join("\n");
        setLogSnippet({ label: humanArtifactLabel(logArt), text: tail });
      })
      .catch(() => {
        // ignore log fetch failure
      });
    return () => controller.abort();
  }, [artifacts, cases.length, isFailed, loading, requirementId, run]);

  const sortedCases = useMemo(
    () =>
      [...cases].sort(
        (a, b) => (caseStatusMeta[a.status]?.order ?? 9) - (caseStatusMeta[b.status]?.order ?? 9),
      ),
    [cases],
  );

  const htmlArtifact = artifacts.find(
    (a) => a.path === "report.html" || a.name.toLowerCase().endsWith(".html"),
  );
  const debugArtifacts = artifacts.filter(
    (a) => !a.path.includes("/") && a.path !== htmlArtifact?.path,
  );

  const rMeta = runStatusMeta[run.status];

  return (
    <div className="e2e-result-card">
      {/* Result Header */}
      <div className="e2e-result-head">
        <div className="e2e-result-summary">
          <span className={`pill ${rMeta.tone}`}>{rMeta.label}</span>
          <strong>
            #{run.sequence} {run.purpose === "acceptance" ? "正式验收" : "诊断调试"}
          </strong>
          <span className="muted">
            {run.counts.total > 0
              ? `${run.counts.passed}/${run.counts.total} 通过`
              : isRunning
                ? "正在执行中..."
                : "未执行到用例"}
            {" · "}
            {formatDuration(run.duration_ms)}
            {" · "}
            {scopeLabelMap[run.scope] ?? run.scope}
          </span>
          {run.managed_port && <code className="muted">自动端口 {run.managed_port}</code>}
          {run.cleanup_pending && <span className="pill warning">进程清理待确认，端口保留</span>}
          {isStaleFormal && <span className="pill neutral">历史快照</span>}
          {!run.environment_confirmed && run.purpose === "acceptance" && (
            <span className="pill warning">待确认环境</span>
          )}
          {run.feedback_id && <span className="pill active">已提交修复反馈</span>}
        </div>

        <div className="button-row" style={{ gap: "0.5rem" }}>
          {isRunning && (
            <button
              type="button"
              className="button danger"
              disabled={busyKey === `cancel:${run.e2e_run_id}`}
              onClick={() => onCancel(run.e2e_run_id)}
            >
              {busyKey === `cancel:${run.e2e_run_id}` ? "终止中..." : "终止运行"}
            </button>
          )}
          {canConfirmEnv && (
            <button
              type="button"
              className="button ghost"
              disabled={busyKey === `confirm:${run.e2e_run_id}`}
              onClick={() => onConfirmEnv(run.e2e_run_id)}
            >
              {busyKey === `confirm:${run.e2e_run_id}` ? "确认中..." : "确认环境一致"}
            </button>
          )}
          {canSubmitFeedback && (
            <button
              type="button"
              className="button primary"
              disabled={busyKey === `feedback:${run.e2e_run_id}`}
              onClick={() => onSubmitFeedback(run.e2e_run_id)}
            >
              {busyKey === `feedback:${run.e2e_run_id}` ? "提交中..." : "提交失败反馈并修复"}
            </button>
          )}
          {htmlArtifact && (
            <a
              href={requirementsApi.e2eArtifactUrl(requirementId, run.e2e_run_id, htmlArtifact.path)}
              target="_blank"
              rel="noopener noreferrer"
              className="button ghost"
            >
              打开完整报告
            </a>
          )}
        </div>
      </div>

      {run.base_url && <p className="muted">本次服务地址：<code>{run.base_url}</code></p>}
      {/* Run-level error & pre-case failure diagnosis */}
      {run.error_message && (
        <div className="e2e-error-box">
          <div className="e2e-error-headline">
            {cases.length === 0 ? "前置准备或启动阶段失败" : "执行异常"}
          </div>
          <div className="e2e-error-detail">{run.error_message}</div>
        </div>
      )}

      {run.missing_required_case_ids.length > 0 && (
        <div className="e2e-warning-note">
          缺少必跑用例：{run.missing_required_case_ids.join("、")}
        </div>
      )}

      {loading ? (
        <p className="muted" style={{ padding: "0.5rem 0" }}>
          正在加载用例结果...
        </p>
      ) : error ? (
        <p className="error">{error}</p>
      ) : sortedCases.length === 0 ? (
        <div className="e2e-empty-cases">
          {isRunning ? (
            <p className="muted">正在准备环境并执行测试，页面会自动刷新进度...</p>
          ) : logSnippet ? (
            <div className="form-stack">
              <div className="e2e-sub-label">关键日志摘录（{logSnippet.label} 末尾）</div>
              <pre className="e2e-log-pre">{logSnippet.text}</pre>
            </div>
          ) : (
            <p className="muted">本次运行未产生用例明细，可展开下方调试日志查看原因。</p>
          )}
        </div>
      ) : (
        <div className="e2e-case-list">
          {sortedCases.map((item) => (
            <CaseCard
              key={`${run.e2e_run_id}:${item.case_id}`}
              requirementId={requirementId}
              runId={run.e2e_run_id}
              item={item}
              artifacts={artifacts}
              artifactPaths={artifactPaths}
              onPreviewImage={(url, title) => setLightbox({ url, title })}
            />
          ))}
        </div>
      )}

      {/* Footer metadata & collapsible debug files */}
      <div className="e2e-result-footer">
        <span className="field-hint">
          开始于 {formatDateTime(run.started_at)}
          {run.finished_at ? ` · 结束于 ${formatDateTime(run.finished_at)}` : ""}
        </span>
        {debugArtifacts.length > 0 && (
          <details className="e2e-debug-files">
            <summary>调试日志与原始产物（{debugArtifacts.length}）</summary>
            <div className="e2e-debug-links">
              {debugArtifacts.map((art) => (
                <a
                  key={art.path}
                  href={requirementsApi.e2eArtifactUrl(requirementId, run.e2e_run_id, art.path)}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="e2e-debug-chip"
                >
                  {humanArtifactLabel(art)}
                </a>
              ))}
            </div>
          </details>
        )}
      </div>

      {/* Lightbox for screenshot */}
      {lightbox && (
        <div
          className="e2e-lightbox"
          role="dialog"
          aria-modal="true"
          aria-label={lightbox.title}
          onClick={() => setLightbox(null)}
        >
          <div className="e2e-lightbox-inner" onClick={(e) => e.stopPropagation()}>
            <div className="e2e-lightbox-bar">
              <strong>{lightbox.title}</strong>
              <div className="button-row" style={{ gap: "0.5rem" }}>
                <a
                  href={lightbox.url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="button ghost"
                >
                  新窗口打开原图
                </a>
                <button type="button" className="button ghost" onClick={() => setLightbox(null)}>
                  关闭
                </button>
              </div>
            </div>
            <img src={lightbox.url} alt={lightbox.title} />
          </div>
        </div>
      )}
    </div>
  );
}
