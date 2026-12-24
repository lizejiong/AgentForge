import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import {
  requirementsApi,
  type E2eAcceptanceSnapshot,
  type E2eAcceptanceStatus,
  type E2eOverviewResponse,
  type E2eRunStatus,
  type ProjectE2eConfig,
  type RequirementStatus,
} from "../api/requirements";
import { formatDateTime, type Tone } from "../run/model";
import { E2eConfigDrawer, type E2eConfigState } from "./E2eConfigDrawer";
import { E2eRunDetailView, formatDuration } from "./E2eRunDetailView";

const e2eStatusMeta: Record<E2eAcceptanceStatus, { label: string; tone: Tone; hint: string }> = {
  not_applicable: { label: "未启用", tone: "neutral", hint: "当前需求未启用 E2E 验收。" },
  waiting_repos: { label: "等待开发完成", tone: "active", hint: "各业务仓完成交付后即可执行正式验收。" },
  pending: { label: "待执行验收", tone: "warning", hint: "确认下方环境配置后，点击「运行正式验收」开始。" },
  running: { label: "验收执行中", tone: "active", hint: "正在运行端到端用例，页面会自动更新结果。" },
  passed: { label: "验收已通过", tone: "good", hint: "所有必跑用例已通过，满足 E2E 验收门禁。" },
  failed: { label: "验收未通过", tone: "danger", hint: "存在失败用例，可直接查看下方现场并提交给 Agent 修复。" },
  error: { label: "执行异常", tone: "danger", hint: "运行过程中发生异常，请查看下方报错与日志。" },
  canceled: { label: "已取消", tone: "warning", hint: "上次执行已手动取消，可随时重新运行。" },
  timed_out: { label: "执行超时", tone: "danger", hint: "上次执行超时，请检查被测服务响应后重试。" },
  interrupted: { label: "执行中断", tone: "danger", hint: "上次执行意外中断，请重新发起正式验收。" },
  waived: { label: "已受控豁免", tone: "warning", hint: "当前代码快照已豁免 E2E 门禁，代码变更后将自动失效。" },
  stale: { label: "代码已更新待复测", tone: "warning", hint: "需求代码已发生变更，需重新运行正式验收。" },
};

const runStatusMeta: Record<E2eRunStatus, { label: string; tone: Tone }> = {
  queued: { label: "排队中", tone: "active" },
  running: { label: "运行中", tone: "active" },
  passed: { label: "通过", tone: "good" },
  failed: { label: "未通过", tone: "danger" },
  error: { label: "异常", tone: "danger" },
  canceled: { label: "已取消", tone: "warning" },
  timed_out: { label: "超时", tone: "danger" },
  interrupted: { label: "中断", tone: "danger" },
};

const SENSITIVE_KEY_RE = /(SECRET|TOKEN|PASSWORD|PASS|COOKIE|API_KEY)/i;

const INITIAL_CONFIG: E2eConfigState = {
  frontendMode: "external",
  managedPortMode: "fixed",
  baseUrl: "http://127.0.0.1:5173",
  backendUrl: "",
  devServerCommand: "npm run dev",
  devServerReadyUrl: "",
  devServerEnvText: "",
  authMode: "none",
  authCookie: "",
  loginUrl: "",
  authUser: "",
  authPass: "",
  openaiBaseUrl: "",
  midsceneModelName: "",
  openaiApiKey: "",
  e2eEnvText: "",
};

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
  const trimmed = raw.trim();
  if (!trimmed) return [];
  if (trimmed.startsWith("[")) {
    try {
      const parsed: unknown = JSON.parse(trimmed);
      if (
        Array.isArray(parsed) &&
        parsed.length > 0 &&
        parsed.every((item) => typeof item === "string" && item.trim().length > 0)
      ) {
        return parsed;
      }
    } catch {
      // Fall through to shell-style token parsing
    }
  }
  const args: string[] = [];
  const pattern = /"([^"]*)"|'([^']*)'|(\S+)/g;
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(trimmed)) !== null) {
    const token = match[1] ?? match[2] ?? match[3] ?? "";
    if (token) args.push(token);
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

  const [config, setConfig] = useState<E2eConfigState>(INITIAL_CONFIG);
  const [scope, setScope] = useState<"req" | "p0" | "all">("req");
  const [environmentConfirmed, setEnvironmentConfirmed] = useState(false);
  const [configDrawerOpen, setConfigDrawerOpen] = useState(false);
  const [showMoreActions, setShowMoreActions] = useState(false);
  const [showWaiverForm, setShowWaiverForm] = useState(false);
  const [waiverReason, setWaiverReason] = useState("");
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);

  const hydratedProjectCfgRef = useRef<string | null>(null);
  const pollInFlightRef = useRef(false);

  const updateConfig = useCallback(
    <K extends keyof E2eConfigState>(key: K, value: E2eConfigState[K]) => {
      setConfig((prev) => ({ ...prev, [key]: value }));
      setEnvironmentConfirmed(false);
      setNotice("");
    },
    [],
  );

  const applyProjectConfig = useCallback((cfg: ProjectE2eConfig) => {
    setConfig((prev) => ({
      ...prev,
      baseUrl: cfg.base_url || prev.baseUrl,
      backendUrl: cfg.backend_url || "",
      frontendMode: cfg.frontend_service_mode || "external",
      managedPortMode: cfg.managed_port_mode || "fixed",
      devServerCommand:
        cfg.dev_server_command.length > 0 ? cfg.dev_server_command.join(" ") : prev.devServerCommand,
      devServerReadyUrl: cfg.dev_server_ready_url || "",
      devServerEnvText: formatKeyValueLines(cfg.dev_server_env),
      authMode: cfg.auth_mode || "none",
      loginUrl: cfg.login_url || "",
      authUser: cfg.auth_user || "",
      openaiBaseUrl: cfg.openai_base_url || "",
      midsceneModelName: cfg.midscene_model_name || "",
      e2eEnvText: formatKeyValueLines(cfg.e2e_env),
    }));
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

  const activeRun =
    runs.find((r) => r.e2e_run_id === selectedRunId) ?? runs[0] ?? null;
  const isActiveRunStaleFormal = Boolean(
    activeRun &&
      activeRun.purpose === "acceptance" &&
      currentAcceptance?.current_snapshot &&
      !snapshotsEqual(activeRun.snapshot, currentAcceptance.current_snapshot),
  );

  const handleSaveProjectDefaults = async () => {
    const devEnv = parseKeyValueLines(config.devServerEnvText);
    const e2eEnv = parseKeyValueLines(config.e2eEnvText);
    for (const k of [...Object.keys(devEnv), ...Object.keys(e2eEnv)]) {
      if (SENSITIVE_KEY_RE.test(k)) {
        setError(`环境变量 ${k} 包含敏感凭证关键词，不能保存到项目默认配置，请仅在单次运行时填写。`);
        return;
      }
    }
    setBusyKey("save-project-cfg");
    setError("");
    setNotice("");
    try {
      await requirementsApi.saveProjectE2eConfig(projectId, {
        base_url: config.baseUrl.trim(),
        backend_url: config.backendUrl.trim(),
        frontend_service_mode: config.frontendMode,
        managed_port_mode: config.frontendMode === "managed" ? config.managedPortMode : "fixed",
        dev_server_command:
          config.frontendMode === "managed"
            ? parseCommandArgs(config.devServerCommand.trim() || "npm run dev")
            : [],
        dev_server_ready_url: config.frontendMode === "managed" ? config.devServerReadyUrl.trim() : "",
        dev_server_env: config.frontendMode === "managed" ? devEnv : {},
        auth_mode: config.authMode,
        login_url: config.authMode === "password" ? config.loginUrl.trim() : "",
        auth_user: config.authMode === "password" ? config.authUser.trim() : "",
        openai_base_url: config.openaiBaseUrl.trim(),
        midscene_model_name: config.midsceneModelName.trim(),
        e2e_env: e2eEnv,
      });
      setNotice("已保存为项目默认配置（Cookie、密码与 API Key 不会持久化）。");
      await loadOverview({ silent: true });
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusyKey("");
    }
  };

  const launchRun = async (purpose: "acceptance" | "diagnostic") => {
    const cleanUrl = config.baseUrl.trim();
    if (!cleanUrl) {
      setError("请先在「环境设置」中填写前端访问地址。");
      setConfigDrawerOpen(true);
      return;
    }
    setBusyKey(`run:${purpose}`);
    setError("");
    setNotice("");
    setShowMoreActions(false);
    try {
      const devEnv =
        config.frontendMode === "managed" ? parseKeyValueLines(config.devServerEnvText) : undefined;
      const e2eEnv = parseKeyValueLines(config.e2eEnvText);
      const res = await requirementsApi.runE2e(requirementId, {
        base_url: cleanUrl,
        ...(config.backendUrl.trim() ? { backend_url: config.backendUrl.trim() } : {}),
        purpose,
        scope,
        environment_confirmed: environmentConfirmed,
        frontend_service_mode: config.frontendMode,
        managed_port_mode: config.frontendMode === "managed" ? config.managedPortMode : "fixed",
        ...(config.frontendMode === "managed"
          ? {
              dev_server_command: parseCommandArgs(
                config.devServerCommand.trim() || "npm run dev",
              ),
              ...(config.devServerReadyUrl.trim()
                ? { dev_server_ready_url: config.devServerReadyUrl.trim() }
                : {}),
              ...(devEnv && Object.keys(devEnv).length > 0 ? { dev_server_env: devEnv } : {}),
            }
          : {}),
        auth_mode: config.authMode,
        ...(config.authMode === "cookie" && config.authCookie.trim()
          ? { auth_cookie: config.authCookie.trim() }
          : {}),
        ...(config.authMode === "password"
          ? {
              ...(config.loginUrl.trim() ? { login_url: config.loginUrl.trim() } : {}),
              ...(config.authUser.trim() ? { auth_user: config.authUser.trim() } : {}),
              ...(config.authPass ? { auth_pass: config.authPass } : {}),
            }
          : {}),
        ...(config.openaiBaseUrl.trim() ? { openai_base_url: config.openaiBaseUrl.trim() } : {}),
        ...(config.midsceneModelName.trim()
          ? { midscene_model_name: config.midsceneModelName.trim() }
          : {}),
        ...(config.openaiApiKey.trim() ? { openai_api_key: config.openaiApiKey.trim() } : {}),
        ...(Object.keys(e2eEnv).length > 0 ? { env_overrides: e2eEnv } : {}),
        sync: false,
      });
      setSelectedRunId(null); // Always switch to the newly launched run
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

  const authSummary =
    config.authMode === "cookie"
      ? config.authCookie
        ? "Cookie 已填写"
        : "Cookie（待填写）"
      : config.authMode === "password"
        ? `账号登录${config.authUser ? ` (${config.authUser})` : ""}`
        : "无需登录";

  const modeSummary =
    config.frontendMode === "managed"
      ? `自动启动 (${config.devServerCommand.trim() || "npm run dev"})`
      : "外部已启动";

  return (
    <section className="panel form-stack e2e-panel" aria-label="E2E 端到端验收">
      {/* 1. Status Header + Primary Actions */}
      <div className="e2e-header">
        <div className="e2e-header-main">
          <div className="e2e-title-row">
            <h3>E2E 端到端验收</h3>
            <span className={`pill ${stMeta.tone}`}>{stMeta.label}</span>
            {e2ePlan?.target_repo_id && (
              <span className="field-hint">目标仓：{e2ePlan.target_repo_id}</span>
            )}
          </div>
          <p className="e2e-status-hint">
            {currentAcceptance?.reasons?.length
              ? currentAcceptance.reasons.join("；")
              : stMeta.hint}
          </p>
          {currentAcceptance && currentAcceptance.required_case_ids.length > 0 && (
            <div className="e2e-required-cases">
              <span className="field-hint">必跑用例：</span>
              {currentAcceptance.required_case_ids.map((id) => (
                <code key={id} className="e2e-case-chip">
                  {id}
                </code>
              ))}
            </div>
          )}
        </div>

        <div className="e2e-header-actions">
          <button
            type="button"
            className="button ghost"
            onClick={() => void loadOverview()}
            disabled={loading}
          >
            {loading ? "刷新中..." : "刷新"}
          </button>
          <button
            type="button"
            className="button ghost"
            onClick={() => setConfigDrawerOpen(true)}
          >
            环境设置
          </button>
          <div className="e2e-more-wrap">
            <button
              type="button"
              className="button ghost"
              onClick={() => setShowMoreActions((v) => !v)}
            >
              更多 ▾
            </button>
            {showMoreActions && (
              <div className="e2e-more-menu">
                <div className="e2e-more-scope">
                  <span className="field-hint">执行范围</span>
                  <select
                    value={scope}
                    onChange={(e) => {
                      setScope(e.target.value as "req" | "p0" | "all");
                      setEnvironmentConfirmed(false);
                    }}
                  >
                    <option value="req">本需求用例</option>
                    <option value="p0">P0 核心回归</option>
                    <option value="all">全量用例</option>
                  </select>
                </div>
                <button
                  type="button"
                  className="e2e-more-item"
                  disabled={busyKey === "run:diagnostic"}
                  onClick={() => void launchRun("diagnostic")}
                >
                  运行诊断调试（不影响正式门禁）
                </button>
                {!activeWaiver && currentAcceptance?.ready && (
                  <button
                    type="button"
                    className="e2e-more-item is-danger"
                    onClick={() => {
                      setShowMoreActions(false);
                      setShowWaiverForm((v) => !v);
                    }}
                  >
                    {showWaiverForm ? "收起受控豁免" : "申请受控豁免"}
                  </button>
                )}
              </div>
            )}
          </div>
          <button
            type="button"
            className="button primary"
            disabled={busyKey.startsWith("run:") || !currentAcceptance?.ready}
            onClick={() => void launchRun("acceptance")}
          >
            {busyKey === "run:acceptance" ? "启动中..." : "运行正式验收"}
          </button>
        </div>
      </div>

      {/* 2. Compact Environment Strip */}
      <div className="e2e-env-strip">
        <div className="e2e-env-summary">
          <span>
            <strong>前端</strong> <code>{config.baseUrl || "未配置"}</code>
          </span>
          {config.backendUrl && (
            <span>
              <strong>后端</strong> <code>{config.backendUrl}</code>
            </span>
          )}
          <span className="muted">{modeSummary}</span>
          <span className="muted">{authSummary}</span>
          <button
            type="button"
            className="e2e-link-btn"
            onClick={() => setConfigDrawerOpen(true)}
          >
            修改配置
          </button>
        </div>

        <label className="e2e-confirm-check">
          <input
            type="checkbox"
            checked={environmentConfirmed}
            onChange={(e) => setEnvironmentConfirmed(e.target.checked)}
          />
          <span>确认环境与当前需求版本一致</span>
        </label>
      </div>

      {error && <p className="error">{error}</p>}
      {notice && !configDrawerOpen && <p className="e2e-notice-banner">{notice}</p>}

      {/* Active Waiver Banner */}
      {activeWaiver && (
        <div className="e2e-waiver-banner">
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
      )}

      {/* Controlled Waiver Form */}
      {showWaiverForm && !activeWaiver && (
        <form className="e2e-waiver-form form-stack" onSubmit={(e) => void handleWaive(e)}>
          <label className="form-stack">
            <span className="field-label">受控豁免原因（仅对当前代码快照生效，代码变更后自动失效）</span>
            <textarea
              rows={2}
              value={waiverReason}
              onChange={(e) => setWaiverReason(e.target.value)}
              placeholder="例如：第三方沙箱维护中，已在预发环境人工核验通过。"
              required
            />
          </label>
          <div className="button-row" style={{ gap: "0.5rem" }}>
            <button type="submit" className="button danger" disabled={busyKey === "waive"}>
              {busyKey === "waive" ? "提交中..." : "确认豁免"}
            </button>
            <button
              type="button"
              className="button ghost"
              onClick={() => setShowWaiverForm(false)}
            >
              取消
            </button>
          </div>
        </form>
      )}

      {/* 3. Active / Latest Run Result (Directly Visible) */}
      {activeRun ? (
        <E2eRunDetailView
          requirementId={requirementId}
          run={activeRun}
          isStaleFormal={isActiveRunStaleFormal}
          busyKey={busyKey}
          onCancel={(id) => void handleCancel(id)}
          onConfirmEnv={(id) => void handleConfirmEnv(id)}
          onSubmitFeedback={(id) => void handleSubmitFeedback(id)}
        />
      ) : (
        <div className="e2e-empty-state">
          <p className="muted">尚无 E2E 执行记录。确认上方环境后即可发起正式验收。</p>
        </div>
      )}

      {/* 4. Compact Run History Switcher (only when >1 runs) */}
      {runs.length > 1 && (
        <div className="e2e-history-section">
          <div className="e2e-history-title">历史执行记录（{runs.length}）</div>
          <div className="e2e-history-list">
            {runs.map((run) => {
              const rMeta = runStatusMeta[run.status];
              const isSelected = activeRun?.e2e_run_id === run.e2e_run_id;
              return (
                <button
                  key={run.e2e_run_id}
                  type="button"
                  className={`e2e-history-row ${isSelected ? "is-selected" : ""}`}
                  onClick={() => setSelectedRunId(run.e2e_run_id)}
                >
                  <span className="e2e-history-seq">#{run.sequence}</span>
                  <span className={`pill ${rMeta.tone}`}>{rMeta.label}</span>
                  <span>{run.purpose === "acceptance" ? "正式验收" : "诊断"}</span>
                  <span className="muted">
                    {run.counts.total > 0 ? `${run.counts.passed}/${run.counts.total} 通过` : "无用例"}
                  </span>
                  <span className="muted">{formatDuration(run.duration_ms)}</span>
                  <span className="muted e2e-history-time">{formatDateTime(run.started_at)}</span>
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* Environment Config Drawer */}
      <E2eConfigDrawer
        open={configDrawerOpen}
        config={config}
        hasProjectDefaults={Boolean(overview?.project_e2e_config)}
        savingDefaults={busyKey === "save-project-cfg"}
        notice={notice}
        error={error}
        onChange={updateConfig}
        onSaveDefaults={() => void handleSaveProjectDefaults()}
        onClose={() => setConfigDrawerOpen(false)}
      />
    </section>
  );
}
