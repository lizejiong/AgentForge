import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import {
  requirementsApi,
  type E2eAcceptanceSnapshot,
  type E2eAcceptanceStatus,
  type E2eOverviewResponse,
  type E2eRunDetailResponse,
  type E2eRunStatus,
  type E2eRunSummary,
  type ProjectE2eConfig,
  type RequirementStatus,
} from "../api/requirements";
import { formatDateTime, type Tone } from "../run/model";

const e2eStatusMeta: Record<E2eAcceptanceStatus, { label: string; tone: Tone }> = {
  not_applicable: { label: "未启用 E2E", tone: "neutral" },
  waiting_repos: { label: "等待各仓完成", tone: "active" },
  pending: { label: "待执行正式验收", tone: "warning" },
  running: { label: "E2E 执行中", tone: "active" },
  passed: { label: "E2E 验收通过", tone: "good" },
  failed: { label: "E2E 验收失败", tone: "danger" },
  error: { label: "E2E 执行异常", tone: "danger" },
  canceled: { label: "已取消", tone: "warning" },
  timed_out: { label: "执行超时", tone: "danger" },
  interrupted: { label: "执行中断", tone: "danger" },
  waived: { label: "已受控豁免", tone: "warning" },
  stale: { label: "代码已变更待复测", tone: "warning" },
};

const runStatusMeta: Record<E2eRunStatus, { label: string; tone: Tone }> = {
  queued: { label: "排队中", tone: "active" },
  running: { label: "运行中", tone: "active" },
  passed: { label: "通过", tone: "good" },
  failed: { label: "失败", tone: "danger" },
  error: { label: "异常", tone: "danger" },
  canceled: { label: "已取消", tone: "warning" },
  timed_out: { label: "超时", tone: "danger" },
  interrupted: { label: "中断", tone: "danger" },
};

const SENSITIVE_KEY_RE = /(SECRET|TOKEN|PASSWORD|PASS|COOKIE|API_KEY)/i;

function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "0s";
  if (ms < 1000) return `${ms}ms`;
  const sec = ms / 1000;
  return sec < 60 ? `${sec.toFixed(1)}s` : `${Math.floor(sec / 60)}m ${Math.round(sec % 60)}s`;
}

function parseKeyValueLines(raw: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    const eq = trimmed.indexOf("=");
    if (eq <= 0) continue;
    const key = trimmed.slice(0, eq).trim();
    const val = trimmed.slice(eq + 1).trim();
    if (key) out[key] = val;
  }
  return out;
}

function formatKeyValueLines(map?: Record<string, string> | null): string {
  if (!map) return "";
  return Object.entries(map)
    .map(([k, v]) => `${k}=${v}`)
    .join("\n");
}

function parseCommandArgs(raw: string): string[] {
  const args: unknown = JSON.parse(raw);
  if (!Array.isArray(args) || typeof args[0] !== "string" || !args[0].trim()
      || args.some((arg) => typeof arg !== "string" || arg.includes("\u0000"))) {
    throw new Error("前端启动命令须填写 JSON 参数数组，例如 [\"npm\", \"run\", \"dev\"]。");
  }
  return args;
}

function snapshotsEqual(
  a: E2eAcceptanceSnapshot | null | undefined,
  b: E2eAcceptanceSnapshot | null | undefined,
): boolean {
  if (!a || !b) return false;
  if (a.plan_hash !== b.plan_hash || a.revision !== b.revision) return false;
  const aKeys = Object.keys(a.versions).sort();
  const bKeys = Object.keys(b.versions).sort();
  if (aKeys.length !== bKeys.length) return false;
  return aKeys.every((k, idx) => k === bKeys[idx] && a.versions[k] === b.versions[k]);
}

function E2eRunDetailBox({
  requirementId,
  run,
}: {
  requirementId: string;
  run: E2eRunSummary;
}) {
  const [detailRes, setDetailRes] = useState<E2eRunDetailResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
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

  if (loading) return <p className="muted">正在加载用例明细...</p>;
  if (error) return <p className="error">{error}</p>;

  const cases = detailRes?.detail?.cases ?? [];
  const artifacts = detailRes?.artifacts ?? [];
  const artifactPaths = new Set(artifacts.map((a) => a.path));
  const htmlArtifact = artifacts.find(
    (a) => a.path === "report.html" || a.name.toLowerCase().endsWith(".html"),
  );
  const topArtifacts = artifacts.filter(
    (a) => !a.path.includes("/") && a.path !== htmlArtifact?.path,
  );

  return (
    <div
      className="form-stack"
      style={{
        marginTop: "0.75rem",
        paddingTop: "0.75rem",
        borderTop: "1px solid var(--border-subtle, #e5e7eb)",
      }}
    >
      <div
        className="button-row"
        style={{ justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: "0.5rem" }}
      >
        <span className="muted">
          运行 ID：<code>{run.e2e_run_id}</code> · 来源：
          {run.origin === "local_run" ? "本机执行" : "报告导入"} · 范围：{run.scope}
        </span>
        <div className="button-row" style={{ gap: "0.4rem", flexWrap: "wrap" }}>
          {htmlArtifact && (
            <a
              href={requirementsApi.e2eArtifactUrl(requirementId, run.e2e_run_id, htmlArtifact.path)}
              target="_blank"
              rel="noopener noreferrer"
              className="button ghost"
            >
              打开 HTML 报告
            </a>
          )}
          {topArtifacts.map((art) => (
            <a
              key={art.path}
              href={requirementsApi.e2eArtifactUrl(requirementId, run.e2e_run_id, art.path)}
              target="_blank"
              rel="noopener noreferrer"
              className="button ghost"
            >
              {art.name}
            </a>
          ))}
        </div>
      </div>

      {run.error_message && (
        <div className="error" style={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }}>
          {run.error_message}
        </div>
      )}

      {run.missing_required_case_ids.length > 0 && (
        <p className="muted">缺失必跑用例：{run.missing_required_case_ids.join(", ")}</p>
      )}

      {cases.length === 0 ? (
        <p className="muted">暂无用例明细记录。</p>
      ) : (
        <div className="form-stack">
          {cases.map((c) => {
            const cTone: Tone =
              c.status === "passed"
                ? "good"
                : c.status === "skipped"
                  ? "neutral"
                  : "danger";
            const cleanShot = c.screenshot_path?.replace(/^\/+/, "") ?? "";
            const cleanVideo = c.video_path?.replace(/^\/+/, "") ?? "";
            const screenshotUrl =
              cleanShot && (artifacts.length === 0 || artifactPaths.has(cleanShot))
                ? requirementsApi.e2eArtifactUrl(requirementId, run.e2e_run_id, cleanShot)
                : "";
            const videoUrl =
              c.video_status === "playable" &&
              cleanVideo &&
              (artifacts.length === 0 || artifactPaths.has(cleanVideo))
                ? requirementsApi.e2eArtifactUrl(requirementId, run.e2e_run_id, cleanVideo)
                : "";
            return (
              <div
                key={c.case_id}
                style={{
                  padding: "0.6rem 0.75rem",
                  borderRadius: "8px",
                  border: "1px solid var(--border-subtle, #e5e7eb)",
                }}
              >
                <div
                  className="button-row"
                  style={{ justifyContent: "space-between", alignItems: "center" }}
                >
                  <div>
                    <strong>{c.case_id}</strong> · {c.name}{" "}
                    <span className="muted">({formatDuration(c.duration_ms)})</span>
                  </div>
                  <span className={`pill ${cTone}`}>{c.status}</span>
                </div>

                {c.error_summary && (
                  <p className="error" style={{ marginTop: "0.4rem", whiteSpace: "pre-wrap" }}>
                    {c.error_summary}
                  </p>
                )}

                {c.failed_requests.length > 0 && (
                  <div className="muted" style={{ marginTop: "0.35rem", fontSize: "0.85rem" }}>
                    失败请求：
                    <ul style={{ margin: "0.25rem 0 0 1.2rem" }}>
                      {c.failed_requests.slice(0, 5).map((req, idx) => (
                        <li key={`${req.method}-${req.url}-${idx}`}>
                          <code>
                            {req.method} {req.url}
                          </code>{" "}
                          → HTTP {req.status ?? "ERR"}
                          {req.trace_id ? ` (trace=${req.trace_id})` : ""}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                {(screenshotUrl || videoUrl) && (
                  <div className="button-row" style={{ marginTop: "0.5rem", gap: "0.5rem" }}>
                    {screenshotUrl && (
                      <a
                        href={screenshotUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="button ghost"
                      >
                        查看失败截图
                      </a>
                    )}
                    {videoUrl && (
                      <a
                        href={videoUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="button ghost"
                      >
                        查看录屏
                      </a>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

export function E2eAcceptancePanel({
  snapshot,
  onUpdate,
}: {
  snapshot: RequirementStatus;
  onUpdate: (next: RequirementStatus) => void;
}) {
  const requirementId = snapshot.requirement.requirement_id;
  const projectId = snapshot.requirement.project_id;
  const acceptance = snapshot.e2e_acceptance;
  const e2ePlan = snapshot.requirement.plan?.e2e_test_plan ?? null;
  const enabled = Boolean(acceptance?.enabled || e2ePlan?.enabled);

  const [overview, setOverview] = useState<E2eOverviewResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busyKey, setBusyKey] = useState("");

  // Run form state
  const [purpose, setPurpose] = useState<"acceptance" | "diagnostic">("acceptance");
  const [scope, setScope] = useState<"req" | "p0" | "all">("req");
  const [frontendMode, setFrontendMode] = useState<"external" | "managed">("external");
  const [baseUrl, setBaseUrl] = useState("http://127.0.0.1:5173");
  const [backendUrl, setBackendUrl] = useState("");
  const [devServerCommand, setDevServerCommand] = useState('["npm", "run", "dev"]');
  const [devServerReadyUrl, setDevServerReadyUrl] = useState("");
  const [devServerEnvText, setDevServerEnvText] = useState("");

  // Auth & Vision model & business env state (secrets are ephemeral in memory only)
  const [authMode, setAuthMode] = useState<"none" | "cookie" | "password">("none");
  const [authCookie, setAuthCookie] = useState("");
  const [loginUrl, setLoginUrl] = useState("");
  const [authUser, setAuthUser] = useState("");
  const [authPass, setAuthPass] = useState("");
  const [openaiBaseUrl, setOpenaiBaseUrl] = useState("");
  const [midsceneModelName, setMidsceneModelName] = useState("");
  const [openaiApiKey, setOpenaiApiKey] = useState("");
  const [e2eEnvText, setE2eEnvText] = useState("");

  const [environmentConfirmed, setEnvironmentConfirmed] = useState(false);
  const hydratedProjectCfgRef = useRef<string | null>(null);

  // Expanded run detail & waiver form state
  const [expandedRunId, setExpandedRunId] = useState<string | null>(null);
  const [waiverReason, setWaiverReason] = useState("");
  const [showWaiverForm, setShowWaiverForm] = useState(false);

  const pollInFlightRef = useRef(false);

  // Any change to environment address or execution config resets environmentConfirmed (P1-4)
  const resetConfirm = () => {
    setEnvironmentConfirmed(false);
    setNotice("");
  };

  const applyProjectConfig = useCallback((cfg: ProjectE2eConfig) => {
    if (cfg.base_url) setBaseUrl(cfg.base_url);
    setBackendUrl(cfg.backend_url || "");
    setFrontendMode(cfg.frontend_service_mode || "external");
    if (cfg.dev_server_command.length > 0) {
      setDevServerCommand(JSON.stringify(cfg.dev_server_command));
    }
    setDevServerReadyUrl(cfg.dev_server_ready_url || "");
    setDevServerEnvText(formatKeyValueLines(cfg.dev_server_env));
    setAuthMode(cfg.auth_mode || "none");
    setLoginUrl(cfg.login_url || "");
    setAuthUser(cfg.auth_user || "");
    setOpenaiBaseUrl(cfg.openai_base_url || "");
    setMidsceneModelName(cfg.midscene_model_name || "");
    setE2eEnvText(formatKeyValueLines(cfg.e2e_env));
    setEnvironmentConfirmed(false);
  }, []);

  const loadOverview = useCallback(
    async (options?: { signal?: AbortSignal; silent?: boolean }) => {
      if (!enabled) return;
      const silent = Boolean(options?.silent);
      if (!silent) setLoading(true);
      try {
        const res = await requirementsApi.e2eOverview(requirementId, options?.signal);
        setOverview(res);
        const hydrateKey = projectId || requirementId;
        if (res.project_e2e_config && hydratedProjectCfgRef.current !== hydrateKey) {
          hydratedProjectCfgRef.current = hydrateKey;
          applyProjectConfig(res.project_e2e_config);
        }
      } catch (cause) {
        if ((cause as Error).name !== "AbortError" && !silent) {
          setError((cause as Error).message);
        }
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [applyProjectConfig, enabled, projectId, requirementId],
  );

  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    void loadOverview({ signal: controller.signal });
    return () => controller.abort();
  }, [
    enabled,
    loadOverview,
    snapshot.e2e_acceptance?.status,
    snapshot.e2e_acceptance?.latest_run?.e2e_run_id,
  ]);

  // Poll while any run is active (queued / running)
  const hasActiveRun = Boolean(
    overview?.runs.some((r) => r.status === "queued" || r.status === "running") ||
      acceptance?.status === "running",
  );

  useEffect(() => {
    if (!enabled || !hasActiveRun) return;
    const controller = new AbortController();
    const timer = window.setInterval(() => {
      if (pollInFlightRef.current) return;
      pollInFlightRef.current = true;
      void Promise.allSettled([
        loadOverview({ signal: controller.signal, silent: true }),
        requirementsApi
          .status(requirementId, controller.signal)
          .then((next) => onUpdate(next)),
      ]).finally(() => {
        pollInFlightRef.current = false;
      });
    }, 3000);
    return () => {
      window.clearInterval(timer);
      controller.abort();
      pollInFlightRef.current = false;
    };
  }, [enabled, hasActiveRun, loadOverview, onUpdate, requirementId]);

  if (!enabled) return null;

  const currentAcceptance = overview?.acceptance ?? acceptance;
  const statusKey: E2eAcceptanceStatus = currentAcceptance?.status ?? "pending";
  const stMeta = e2eStatusMeta[statusKey];
  const runs = overview?.runs ?? [];
  const activeWaiver = currentAcceptance?.waiver ?? null;

  const handleSaveProjectDefaults = async () => {
    const devEnv = parseKeyValueLines(devServerEnvText);
    const e2eEnv = parseKeyValueLines(e2eEnvText);
    for (const k of [...Object.keys(devEnv), ...Object.keys(e2eEnv)]) {
      if (SENSITIVE_KEY_RE.test(k)) {
        setError(`环境变量 ${k} 包含敏感凭证关键词，禁止保存到项目默认配置，请仅在单次运行时传入。`);
        return;
      }
    }
    setBusyKey("save-project-cfg");
    setError("");
    setNotice("");
    try {
      await requirementsApi.saveProjectE2eConfig(projectId, {
        base_url: baseUrl.trim(),
        backend_url: backendUrl.trim(),
        frontend_service_mode: frontendMode,
        dev_server_command:
          frontendMode === "managed" ? parseCommandArgs(devServerCommand) : [],
        dev_server_ready_url: frontendMode === "managed" ? devServerReadyUrl.trim() : "",
        dev_server_env: frontendMode === "managed" ? devEnv : {},
        auth_mode: authMode,
        login_url: authMode === "password" ? loginUrl.trim() : "",
        auth_user: authMode === "password" ? authUser.trim() : "",
        openai_base_url: openaiBaseUrl.trim(),
        midscene_model_name: midsceneModelName.trim(),
        e2e_env: e2eEnv,
      });
      setNotice("已保存非敏感环境配置为项目默认值（Cookie、密码与模型 API Key 不会持久化）。");
      await loadOverview({ silent: true });
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusyKey("");
    }
  };

  const handleRunSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const cleanUrl = baseUrl.trim();
    if (!cleanUrl) {
      setError("请填写被测前端 Base URL（例如 http://127.0.0.1:5173）。");
      return;
    }
    setBusyKey("run");
    setError("");
    setNotice("");
    try {
      const devEnv = frontendMode === "managed" ? parseKeyValueLines(devServerEnvText) : undefined;
      const e2eEnv = parseKeyValueLines(e2eEnvText);
      const res = await requirementsApi.runE2e(requirementId, {
        base_url: cleanUrl,
        ...(backendUrl.trim() ? { backend_url: backendUrl.trim() } : {}),
        purpose,
        scope,
        environment_confirmed: environmentConfirmed,
        frontend_service_mode: frontendMode,
        ...(frontendMode === "managed"
          ? {
              dev_server_command: parseCommandArgs(devServerCommand),
              ...(devServerReadyUrl.trim()
                ? { dev_server_ready_url: devServerReadyUrl.trim() }
                : {}),
              ...(devEnv && Object.keys(devEnv).length > 0 ? { dev_server_env: devEnv } : {}),
            }
          : {}),
        auth_mode: authMode,
        ...(authMode === "cookie" && authCookie.trim() ? { auth_cookie: authCookie.trim() } : {}),
        ...(authMode === "password"
          ? {
              ...(loginUrl.trim() ? { login_url: loginUrl.trim() } : {}),
              ...(authUser.trim() ? { auth_user: authUser.trim() } : {}),
              ...(authPass ? { auth_pass: authPass } : {}),
            }
          : {}),
        ...(openaiBaseUrl.trim() ? { openai_base_url: openaiBaseUrl.trim() } : {}),
        ...(midsceneModelName.trim() ? { midscene_model_name: midsceneModelName.trim() } : {}),
        ...(openaiApiKey.trim() ? { openai_api_key: openaiApiKey.trim() } : {}),
        ...(Object.keys(e2eEnv).length > 0 ? { env_overrides: e2eEnv } : {}),
        sync: false,
      });
      onUpdate(res.status);
      await loadOverview();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusyKey("");
    }
  };

  const handleCancel = async (e2eRunId: string) => {
    setBusyKey(`cancel:${e2eRunId}`);
    setError("");
    try {
      const next = await requirementsApi.cancelE2eRun(requirementId, e2eRunId);
      onUpdate(next);
      await loadOverview();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusyKey("");
    }
  };

  const handleConfirmEnv = async (e2eRunId: string) => {
    setBusyKey(`confirm:${e2eRunId}`);
    setError("");
    try {
      const next = await requirementsApi.confirmE2eRunEnvironment(requirementId, e2eRunId);
      onUpdate(next);
      await loadOverview();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusyKey("");
    }
  };

  const handleSubmitFeedback = async (e2eRunId: string) => {
    setBusyKey(`feedback:${e2eRunId}`);
    setError("");
    try {
      const next = await requirementsApi.submitE2eFeedback(requirementId, e2eRunId);
      onUpdate(next);
      await loadOverview();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusyKey("");
    }
  };

  const handleWaive = async (e: FormEvent) => {
    e.preventDefault();
    if (!waiverReason.trim()) {
      setError("请填写豁免原因。");
      return;
    }
    setBusyKey("waive");
    setError("");
    try {
      const next = await requirementsApi.waiveE2e(requirementId, waiverReason.trim());
      onUpdate(next);
      setWaiverReason("");
      setShowWaiverForm(false);
      await loadOverview();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusyKey("");
    }
  };

  const handleRevokeWaiver = async (waiverId: string) => {
    setBusyKey(`revoke:${waiverId}`);
    setError("");
    try {
      const next = await requirementsApi.revokeE2eWaiver(requirementId, waiverId);
      onUpdate(next);
      await loadOverview();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusyKey("");
    }
  };

  return (
    <section className="panel form-stack" aria-label="E2E 端到端验收">
      <div
        className="section-heading"
        style={{ justifyContent: "space-between", alignItems: "center" }}
      >
        <div className="button-row" style={{ alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}>
          <h3>E2E 端到端验收</h3>
          <span className={`pill ${stMeta.tone}`}>{stMeta.label}</span>
          {e2ePlan?.target_repo_id && (
            <span className="muted">目标仓：{e2ePlan.target_repo_id}</span>
          )}
          {overview?.project_e2e_config && (
            <span className="pill neutral">已加载项目级配置</span>
          )}
        </div>
        <button
          type="button"
          className="button ghost"
          onClick={() => void loadOverview()}
          disabled={loading}
        >
          {loading ? "刷新中..." : "刷新"}
        </button>
      </div>

      {error && <p className="error">{error}</p>}
      {notice && <p className="muted">{notice}</p>}

      {currentAcceptance && currentAcceptance.reasons.length > 0 && (
        <div className="muted" style={{ fontSize: "0.9rem" }}>
          {currentAcceptance.reasons.map((reason, idx) => (
            <div key={idx}>• {reason}</div>
          ))}
        </div>
      )}

      {currentAcceptance && currentAcceptance.required_case_ids.length > 0 && (
        <div className="muted" style={{ fontSize: "0.85rem" }}>
          必跑用例（{currentAcceptance.required_case_ids.length}）：
          {currentAcceptance.required_case_ids.join(", ")}
          {currentAcceptance.current_snapshot && (
            <> · 快照版本 rev #{currentAcceptance.current_snapshot.revision}</>
          )}
        </div>
      )}

      {activeWaiver && (
        <div
          style={{
            padding: "0.75rem",
            borderRadius: "8px",
            border: "1px solid var(--border-warning, #f59e0b)",
          }}
        >
          <div
            className="button-row"
            style={{ justifyContent: "space-between", alignItems: "center" }}
          >
            <div>
              <strong>当前生效豁免</strong>：{activeWaiver.reason}{" "}
              <span className="muted">({formatDateTime(activeWaiver.waived_at)})</span>
            </div>
            <button
              type="button"
              className="button danger"
              disabled={busyKey === `revoke:${activeWaiver.waiver_id}`}
              onClick={() => void handleRevokeWaiver(activeWaiver.waiver_id)}
            >
              {busyKey === `revoke:${activeWaiver.waiver_id}` ? "撤销中..." : "撤销豁免"}
            </button>
          </div>
        </div>
      )}

      {/* Launch E2E Run Form */}
      <form className="form-stack" onSubmit={(e) => void handleRunSubmit(e)}>
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))",
            gap: "0.75rem",
          }}
        >
          <label className="form-stack">
            <span className="muted">运行类型</span>
            <select
              value={purpose}
              onChange={(e) => {
                setPurpose(e.target.value as "acceptance" | "diagnostic");
                resetConfirm();
              }}
            >
              <option value="acceptance">正式验收 (acceptance)</option>
              <option value="diagnostic">诊断调试 (diagnostic)</option>
            </select>
          </label>

          <label className="form-stack">
            <span className="muted">执行范围</span>
            <select
              value={scope}
              onChange={(e) => {
                setScope(e.target.value as "req" | "p0" | "all");
                resetConfirm();
              }}
            >
              <option value="req">本需求用例 (req)</option>
              <option value="p0">P0 核心回归 (p0)</option>
              <option value="all">全量用例 (all)</option>
            </select>
          </label>

          <label className="form-stack">
            <span className="muted">前端服务模式</span>
            <select
              value={frontendMode}
              onChange={(e) => {
                setFrontendMode(e.target.value as "external" | "managed");
                resetConfirm();
              }}
            >
              <option value="external">外部已启动服务 (external)</option>
              <option value="managed">托管本机 yarn dev (managed)</option>
            </select>
          </label>

          <label className="form-stack">
            <span className="muted">被测前端 Base URL</span>
            <input
              type="url"
              value={baseUrl}
              onChange={(e) => {
                setBaseUrl(e.target.value);
                resetConfirm();
              }}
              placeholder="http://127.0.0.1:5173"
              required
            />
          </label>

          <label className="form-stack">
            <span className="muted">后端服务地址（本地或远端，可选）</span>
            <input
              type="url"
              value={backendUrl}
              onChange={(e) => {
                setBackendUrl(e.target.value);
                resetConfirm();
              }}
              placeholder="http://127.0.0.1:8000 或 https://staging-api.example.com"
            />
            <span className="muted" style={{ fontSize: "0.78rem" }}>
              将以 <code>E2E_BACKEND_URL</code> 注入 E2E Runner 与托管前端 Dev Server，便于前端同源代理（如 Vite/Webpack proxy）转发 API 并保持登录态 Cookie 同源。
            </span>
          </label>
        </div>

        {frontendMode === "managed" && (
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))",
              gap: "0.75rem",
            }}
          >
            <label className="form-stack">
              <span className="muted">前端启动参数（JSON 数组）</span>
              <input
                type="text"
                value={devServerCommand}
                onChange={(e) => {
                  setDevServerCommand(e.target.value);
                  resetConfirm();
                }}
                placeholder={'["npm", "run", "dev"]'}
              />
            </label>
            <label className="form-stack">
              <span className="muted">就绪探测 URL（可选，默认同 Base URL）</span>
              <input
                type="url"
                value={devServerReadyUrl}
                onChange={(e) => {
                  setDevServerReadyUrl(e.target.value);
                  resetConfirm();
                }}
                placeholder="http://127.0.0.1:5173"
              />
            </label>
            <label className="form-stack">
              <span className="muted">前端业务环境变量（每行 KEY=VALUE，不含凭证）</span>
              <textarea
                rows={2}
                value={devServerEnvText}
                onChange={(e) => {
                  setDevServerEnvText(e.target.value);
                  resetConfirm();
                }}
                placeholder="VITE_API_BASE=http://127.0.0.1:8000"
              />
            </label>
          </div>
        )}

        {/* Auth, Vision Model & Business Env Config */}
        <details className="req-details">
          <summary>认证凭据、视觉模型与业务环境变量配置（凭证仅内存传递，不持久化）</summary>
          <div className="form-stack" style={{ gap: "0.75rem", marginTop: "0.75rem" }}>
            <div
              style={{
                display: "grid",
                gridTemplateColumns: "repeat(auto-fit, minmax(190px, 1fr))",
                gap: "0.75rem",
              }}
            >
              <label className="form-stack">
                <span className="muted">登录认证方式</span>
                <select
                  value={authMode}
                  onChange={(e) => {
                    setAuthMode(e.target.value as "none" | "cookie" | "password");
                    resetConfirm();
                  }}
                >
                  <option value="none">无需认证 (none)</option>
                  <option value="cookie">Cookie 认证 (cookie)</option>
                  <option value="password">账号密码登录 (password)</option>
                </select>
              </label>

              {authMode === "cookie" && (
                <label className="form-stack" style={{ gridColumn: "span 2" }}>
                  <span className="muted">临时 Cookie（仅本次运行有效，不持久化）</span>
                  <input
                    type="password"
                    autoComplete="off"
                    value={authCookie}
                    onChange={(e) => {
                      setAuthCookie(e.target.value);
                      resetConfirm();
                    }}
                    placeholder="session_id=xxx; csrf_token=yyy"
                  />
                </label>
              )}

              {authMode === "password" && (
                <>
                  <label className="form-stack">
                    <span className="muted">登录接口 URL（同源）</span>
                    <input
                      type="text"
                      value={loginUrl}
                      onChange={(e) => {
                        setLoginUrl(e.target.value);
                        resetConfirm();
                      }}
                      placeholder="/api/login"
                    />
                  </label>
                  <label className="form-stack">
                    <span className="muted">测试账号</span>
                    <input
                      type="text"
                      autoComplete="off"
                      value={authUser}
                      onChange={(e) => {
                        setAuthUser(e.target.value);
                        resetConfirm();
                      }}
                      placeholder="qa_user"
                    />
                  </label>
                  <label className="form-stack">
                    <span className="muted">测试密码（仅本次运行有效，不持久化）</span>
                    <input
                      type="password"
                      autoComplete="new-password"
                      value={authPass}
                      onChange={(e) => {
                        setAuthPass(e.target.value);
                        resetConfirm();
                      }}
                      placeholder="••••••••"
                    />
                  </label>
                </>
              )}
            </div>

            <div
              style={{
                display: "grid",
                gridTemplateColumns: "repeat(auto-fit, minmax(190px, 1fr))",
                gap: "0.75rem",
              }}
            >
              <label className="form-stack">
                <span className="muted">视觉模型 Base URL（可选）</span>
                <input
                  type="url"
                  value={openaiBaseUrl}
                  onChange={(e) => {
                    setOpenaiBaseUrl(e.target.value);
                    resetConfirm();
                  }}
                  placeholder="https://api.openai.com/v1"
                />
              </label>
              <label className="form-stack">
                <span className="muted">视觉模型名称（MIDSCENE_MODEL_NAME）</span>
                <input
                  type="text"
                  value={midsceneModelName}
                  onChange={(e) => {
                    setMidsceneModelName(e.target.value);
                    resetConfirm();
                  }}
                  placeholder="gpt-4o / qwen-vl-max"
                />
              </label>
              <label className="form-stack">
                <span className="muted">视觉模型 API Key（仅本次运行有效，不持久化）</span>
                <input
                  type="password"
                  autoComplete="off"
                  value={openaiApiKey}
                  onChange={(e) => {
                    setOpenaiApiKey(e.target.value);
                    resetConfirm();
                  }}
                  placeholder="sk-..."
                />
              </label>
            </div>

            <label className="form-stack">
              <span className="muted">E2E 业务环境变量（每行 KEY=VALUE，仅传给 E2E 测试进程）</span>
              <textarea
                rows={2}
                value={e2eEnvText}
                onChange={(e) => {
                  setE2eEnvText(e.target.value);
                  resetConfirm();
                }}
                placeholder="E2E_TENANT_ID=demo&#10;E2E_FEATURE_FLAG=true"
              />
            </label>

            <div className="button-row" style={{ gap: "0.5rem" }}>
              <button
                type="button"
                className="button ghost"
                disabled={busyKey === "save-project-cfg"}
                onClick={() => void handleSaveProjectDefaults()}
              >
                {busyKey === "save-project-cfg" ? "保存中..." : "保存非敏感环境为项目默认配置"}
              </button>
            </div>
          </div>
        </details>

        <div
          className="button-row"
          style={{
            justifyContent: "space-between",
            alignItems: "center",
            flexWrap: "wrap",
            gap: "0.75rem",
          }}
        >
          <label
            style={{ display: "inline-flex", alignItems: "center", gap: "0.45rem", cursor: "pointer" }}
          >
            <input
              type="checkbox"
              checked={environmentConfirmed}
              onChange={(e) => setEnvironmentConfirmed(e.target.checked)}
            />
            <span>确认被测前后端环境与当前需求版本一致（修改环境配置后需重新勾选）</span>
          </label>

          <div className="button-row" style={{ gap: "0.5rem" }}>
            {!activeWaiver && currentAcceptance?.ready && (
              <button
                type="button"
                className="button ghost"
                onClick={() => setShowWaiverForm((prev) => !prev)}
              >
                {showWaiverForm ? "收起豁免" : "受控豁免"}
              </button>
            )}
            <button
              type="submit"
              className="button primary"
              disabled={busyKey === "run" || (purpose === "acceptance" && !currentAcceptance?.ready)}
            >
              {busyKey === "run" ? "启动中..." : "运行 E2E"}
            </button>
          </div>
        </div>
      </form>

      {showWaiverForm && !activeWaiver && (
        <form
          className="form-stack"
          onSubmit={(e) => void handleWaive(e)}
          style={{
            padding: "0.75rem",
            borderRadius: "8px",
            border: "1px solid var(--border-subtle, #e5e7eb)",
          }}
        >
          <label className="form-stack">
            <span className="muted">
              受控豁免原因（仅针对当前快照版本生效，代码变更后自动失效）
            </span>
            <textarea
              rows={2}
              value={waiverReason}
              onChange={(e) => setWaiverReason(e.target.value)}
              placeholder="例如：第三方支付沙箱维护中，已在预发环境人工核验通过。"
              required
            />
          </label>
          <div className="button-row">
            <button type="submit" className="button danger" disabled={busyKey === "waive"}>
              {busyKey === "waive" ? "提交中..." : "确认豁免当前快照"}
            </button>
          </div>
        </form>
      )}

      {/* Run History */}
      <div className="form-stack">
        <h4>执行历史（{runs.length}）</h4>
        {runs.length === 0 ? (
          <p className="muted">尚无 E2E 执行记录。</p>
        ) : (
          runs.map((run) => {
            const rMeta = runStatusMeta[run.status];
            const isRunning = run.status === "queued" || run.status === "running";
            const isFailed =
              run.status === "failed" ||
              run.status === "error" ||
              run.status === "timed_out" ||
              run.status === "interrupted";
            const isStaleFormal =
              run.purpose === "acceptance" &&
              Boolean(currentAcceptance?.current_snapshot) &&
              !snapshotsEqual(run.snapshot, currentAcceptance?.current_snapshot);
            const canConfirmEnv =
              !isRunning && run.purpose === "acceptance" && !run.environment_confirmed && !isStaleFormal;
            const canSubmitFeedback = isFailed && !run.feedback_id && !isStaleFormal;
            const isExpanded = expandedRunId === run.e2e_run_id;

            return (
              <div
                key={run.e2e_run_id}
                style={{
                  padding: "0.75rem",
                  borderRadius: "8px",
                  border: "1px solid var(--border-subtle, #e5e7eb)",
                }}
              >
                <div
                  className="button-row"
                  style={{
                    justifyContent: "space-between",
                    alignItems: "center",
                    flexWrap: "wrap",
                    gap: "0.5rem",
                  }}
                >
                  <div
                    className="button-row"
                    style={{ alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}
                  >
                    <strong>#{run.sequence}</strong>
                    <span className={`pill ${rMeta.tone}`}>{rMeta.label}</span>
                    <span className="muted">
                      {run.purpose === "acceptance" ? "正式验收" : "诊断"} · {run.counts.passed}/
                      {run.counts.total} 通过 · {formatDuration(run.duration_ms)}
                    </span>
                    {isStaleFormal && <span className="pill neutral">历史快照</span>}
                    {!run.environment_confirmed && run.purpose === "acceptance" && (
                      <span className="pill warning">未确认环境</span>
                    )}
                    {run.feedback_id && <span className="pill active">已转修复反馈</span>}
                    <span className="muted">{formatDateTime(run.started_at)}</span>
                  </div>

                  <div className="button-row" style={{ gap: "0.4rem" }}>
                    {isRunning && (
                      <button
                        type="button"
                        className="button danger"
                        disabled={busyKey === `cancel:${run.e2e_run_id}`}
                        onClick={() => void handleCancel(run.e2e_run_id)}
                      >
                        {busyKey === `cancel:${run.e2e_run_id}` ? "终止中..." : "终止运行"}
                      </button>
                    )}
                    {canConfirmEnv && (
                      <button
                        type="button"
                        className="button ghost"
                        disabled={busyKey === `confirm:${run.e2e_run_id}`}
                        onClick={() => void handleConfirmEnv(run.e2e_run_id)}
                      >
                        {busyKey === `confirm:${run.e2e_run_id}` ? "确认中..." : "确认环境"}
                      </button>
                    )}
                    {canSubmitFeedback && (
                      <button
                        type="button"
                        className="button ghost"
                        disabled={busyKey === `feedback:${run.e2e_run_id}`}
                        onClick={() => void handleSubmitFeedback(run.e2e_run_id)}
                      >
                        {busyKey === `feedback:${run.e2e_run_id}` ? "提交中..." : "提交失败反馈"}
                      </button>
                    )}
                    <button
                      type="button"
                      className="button ghost"
                      onClick={() => setExpandedRunId(isExpanded ? null : run.e2e_run_id)}
                    >
                      {isExpanded ? "收起详情" : "查看详情"}
                    </button>
                  </div>
                </div>

                {isExpanded && <E2eRunDetailBox requirementId={requirementId} run={run} />}
              </div>
            );
          })
        )}
      </div>
    </section>
  );
}
