import { FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { api, DoctorSnapshot, RunSnapshot } from "../api/client";
import {
  IconCheck,
  IconChevronDown,
  IconChevronRight,
  IconClock,
  IconClose,
  IconCpu,
  IconGitBranch,
  IconPlus,
  IconRefresh,
  IconSearch,
} from "../components/Icons";
import {
  entryModeLabel,
  entryModeMeta,
  formatDateTime,
  formatDuration,
  runTitle,
  stages,
  stageStatus,
  statusInfo,
} from "../run/model";

interface Props {
  onSelectRun: (id: string) => void;
}

type FilterKey = "all" | "active" | "waiting" | "completed" | "other";

const shortStageLabel = {
  stage1: "规格",
  stage2: "实现",
  stage3: "验收",
} as const;

export function OverviewPage({ onSelectRun }: Props) {
  const [runs, setRuns] = useState<RunSnapshot[] | null>(null);
  const [listError, setListError] = useState("");
  const [doctor, setDoctor] = useState<DoctorSnapshot | null>(null);
  const [doctorError, setDoctorError] = useState("");
  const [doctorVersion, setDoctorVersion] = useState(0);
  const [envOpen, setEnvOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [entryMode, setEntryMode] = useState("standard");
  const [hitlMode, setHitlMode] = useState("standard");
  const [requirement, setRequirement] = useState("");
  const [manualSpec, setManualSpec] = useState("");
  const [baseRef, setBaseRef] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [launchError, setLaunchError] = useState("");
  const [filter, setFilter] = useState<FilterKey>("all");
  const [query, setQuery] = useState("");
  const form = useRef<HTMLFormElement>(null);
  const envSection = useRef<HTMLElement>(null);

  useEffect(() => {
    const abort = new AbortController();
    let loading = false;
    const refresh = async () => {
      if (loading) return;
      loading = true;
      try {
        const result = await api.listRuns(abort.signal);
        if (!abort.signal.aborted) {
          setRuns(result.runs);
          setListError("");
        }
      } catch (cause) {
        if (!abort.signal.aborted) setListError((cause as Error).message);
      } finally {
        loading = false;
      }
    };
    void refresh();
    const interval = window.setInterval(() => {
      void refresh();
    }, 10000);
    return () => {
      abort.abort();
      window.clearInterval(interval);
    };
  }, []);

  useEffect(() => {
    const abort = new AbortController();
    setDoctorError("");
    api
      .getDoctor(abort.signal)
      .then((result) => {
        if (!abort.signal.aborted) setDoctor(result);
      })
      .catch((cause: Error) => {
        if (!abort.signal.aborted) setDoctorError(cause.message);
      });
    return () => abort.abort();
  }, [doctorVersion]);

  useEffect(() => {
    if (creating) {
      form.current?.querySelector<HTMLElement>("textarea, input")?.focus();
    }
  }, [creating]);

  const counts = useMemo(() => {
    const list = runs ?? [];
    return {
      all: list.length,
      active: list.filter((r) => ["INIT", "RUNNING", "MERGING"].includes(r.status)).length,
      waiting: list.filter((r) => ["PAUSED_HITL", "ESCALATED", "CANCEL_PENDING_CLEANUP"].includes(r.status)).length,
      completed: list.filter((r) => r.status === "COMPLETED").length,
      other: list.filter((r) => ["FAILED", "CANCELED", "CANCELING"].includes(r.status)).length,
    };
  }, [runs]);

  const filteredRuns = useMemo(() => {
    if (!runs) return null;
    const q = query.trim().toLowerCase();
    return runs.filter((run) => {
      if (filter === "active" && !["INIT", "RUNNING", "MERGING"].includes(run.status)) return false;
      if (filter === "waiting" && !["PAUSED_HITL", "ESCALATED", "CANCEL_PENDING_CLEANUP"].includes(run.status)) return false;
      if (filter === "completed" && run.status !== "COMPLETED") return false;
      if (filter === "other" && !["FAILED", "CANCELED", "CANCELING"].includes(run.status)) return false;
      if (!q) return true;
      const haystack = [runTitle(run), run.run_id, run.project_name, run.project_id, run.integration_branch]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return haystack.includes(q);
    });
  }, [runs, filter, query]);

  const readyAdapters = doctor?.adapters.filter((a) => a.installed && a.authenticated).length ?? 0;
  const totalAdapters = doctor?.adapters.length ?? 0;
  const envHealthy = Boolean(doctor?.git_ok && readyAdapters > 0);

  const launch = async (event: FormEvent) => {
    event.preventDefault();
    if (!doctor || submitting) return;
    setSubmitting(true);
    setLaunchError("");
    try {
      const result = await api.createRun({
        project_id: doctor.project_id,
        entry_mode: entryMode,
        hitl_mode: hitlMode,
        requirement_text: requirement,
        manual_spec_text: entryMode === "manual" ? manualSpec : "",
        base_ref: entryMode === "verify" ? baseRef.trim() || undefined : undefined,
      });
      onSelectRun(result.run_id);
    } catch (cause) {
      setLaunchError((cause as Error).message);
    } finally {
      setSubmitting(false);
    }
  };

  const openEnv = () => {
    setEnvOpen((open) => !open);
    if (!envOpen) {
      window.setTimeout(() => envSection.current?.scrollIntoView({ behavior: "smooth", block: "nearest" }), 60);
    }
  };

  return (
    <div className="overview">
      <header className="overview-hero">
        <div>
          <h1>运行列表</h1>
          <div className="overview-subtitle">
            {doctor && <span className="muted">当前工作区 · <strong>{doctor.project_name}</strong></span>}
            {doctor && (
              <button
                type="button"
                className={`env-pill ${envHealthy ? "" : "warn"}`.trim()}
                onClick={openEnv}
                title="点击展开环境预检详情"
              >
                <span className="dot" aria-hidden="true" />
                <span>{doctor.git_ok ? `Git ${doctor.orig_branch ?? "正常"}` : "Git 异常"}</span>
                <span className="muted">·</span>
                <span>{readyAdapters}/{totalAdapters} Agent 就绪</span>
              </button>
            )}
          </div>
        </div>
        <button
          type="button"
          className={creating ? "secondary" : "primary"}
          aria-expanded={creating}
          onClick={() => setCreating((open) => !open)}
        >
          {creating ? <IconClose size={15} /> : <IconPlus size={15} />}
          <span>{creating ? "收起表单" : "新建运行"}</span>
        </button>
      </header>

      {creating && (
        <section className="panel new-run-panel" aria-labelledby="new-run">
          <div className="new-run-header">
            <div>
              <h2 id="new-run">发起新运行</h2>
              <p className="field-hint">目标仓库 · {doctor?.project_name ?? "正在检测工作区…"}</p>
            </div>
            <div className="segmented" role="group" aria-label="流转方式">
              <button type="button" aria-pressed={hitlMode === "standard"} onClick={() => setHitlMode("standard")}>
                人工审批门禁
              </button>
              <button type="button" aria-pressed={hitlMode === "auto"} onClick={() => setHitlMode("auto")}>
                自动流转
              </button>
            </div>
          </div>

          {launchError && (
            <p className="notice danger" role="alert">
              {launchError}
            </p>
          )}

          <form ref={form} className="form-stack" onSubmit={launch}>
            <div className="field-label">
              <span>运行入口</span>
              <div className="mode-grid" role="group" aria-label="运行入口">
                {entryModeMeta.map((mode) => (
                  <button
                    key={mode.value}
                    type="button"
                    className="mode-option"
                    aria-pressed={entryMode === mode.value}
                    onClick={() => setEntryMode(mode.value)}
                  >
                    <strong>{mode.label}</strong>
                    <span>{mode.desc}</span>
                  </button>
                ))}
              </div>
            </div>

            {entryMode !== "verify" && (
              <label className="field-label">
                <span>需求描述</span>
                <textarea
                  rows={3}
                  value={requirement}
                  onChange={(event) => setRequirement(event.target.value)}
                  placeholder="描述你希望 AgentForge 实现或设计的功能目标与约束条件…"
                />
              </label>
            )}

            {entryMode === "manual" && (
              <label className="field-label">
                <span>手写技术方案</span>
                <textarea
                  rows={5}
                  value={manualSpec}
                  onChange={(event) => setManualSpec(event.target.value)}
                  placeholder="粘贴或编写实施规格与关键设计细节…"
                />
              </label>
            )}

            {entryMode === "verify" && (
              <label className="field-label">
                <span>对照分支或提交（可选）</span>
                <input
                  value={baseRef}
                  onChange={(event) => setBaseRef(event.target.value)}
                  placeholder="例如 main 或 commit SHA"
                />
              </label>
            )}

            <div className="form-row-inline">
              <span className="field-hint">
                {hitlMode === "standard" ? "关键阶段将暂停等待你的确认与审阅" : "各阶段通过门禁后将自动推进至验收"}
              </span>
              <div className="inline-actions">
                <button type="button" className="secondary" onClick={() => setCreating(false)}>
                  取消
                </button>
                <button type="submit" className="primary" disabled={!doctor || submitting}>
                  {submitting ? "正在启动…" : "启动运行"}
                </button>
              </div>
            </div>
          </form>
        </section>
      )}

      {runs && runs.length > 0 && (
        <div className="runs-toolbar">
          <div className="filter-pills" role="group" aria-label="状态筛选">
            {(
              [
                ["all", "全部", counts.all],
                ["active", "进行中", counts.active],
                ["waiting", "待处理", counts.waiting],
                ["completed", "已完成", counts.completed],
                ["other", "已结束", counts.other],
              ] as const
            )
              .filter(([key, , count]) => key === "all" || count > 0)
              .map(([key, label, count]) => (
                <button
                  key={key}
                  type="button"
                  className="filter-pill"
                  aria-pressed={filter === key}
                  onClick={() => setFilter(key)}
                >
                  <span>{label}</span>
                  <span className="count">{count}</span>
                </button>
              ))}
          </div>
          {runs.length > 1 && (
            <div className="search-box">
              <IconSearch size={14} />
              <input
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder="筛选标题、分支或 Run ID…"
                aria-label="筛选运行记录"
              />
            </div>
          )}
        </div>
      )}

      <section className="panel runs-panel" aria-label="运行记录">
        {listError && (
          <p className="notice warning" role="status" style={{ margin: 14 }}>
            运行列表暂不可用。{listError}
          </p>
        )}
        {!listError && runs === null && <p className="empty-state">正在读取运行记录…</p>}
        {runs?.length === 0 && <p className="empty-state">暂无运行记录，点击右上角「新建运行」开始第一次流水线。</p>}
        {filteredRuns && runs && runs.length > 0 && filteredRuns.length === 0 && (
          <p className="empty-state">没有符合当前筛选条件的运行记录。</p>
        )}
        {filteredRuns?.map((run) => {
          const state = statusInfo(run.status);
          return (
            <button key={run.run_id} type="button" className="run-list-item" onClick={() => onSelectRun(run.run_id)}>
              <div className="run-list-main">
                <span className="run-list-title">{runTitle(run)}</span>
                <div className="run-list-meta">
                  <span>{run.project_name || run.project_id}</span>
                  <span className="meta-tag">{entryModeLabel[run.entry_mode] ?? run.entry_mode}</span>
                  <span className="meta-tag">{run.hitl_mode === "auto" ? "自动流转" : "人工审批"}</span>
                  {run.integration_branch && (
                    <span className="meta-chip-branch mono">
                      <IconGitBranch size={12} />
                      {run.integration_branch}
                    </span>
                  )}
                  {run.cost.total_duration_ms > 0 && (
                    <span className="meta-chip-branch tabular">
                      <IconClock size={12} />
                      {formatDuration(run.cost.total_duration_ms)}
                    </span>
                  )}
                  {run.cost.invocation_count > 0 && (
                    <span className="meta-chip-branch tabular">
                      <IconCpu size={12} />
                      {run.cost.invocation_count} 次调用
                    </span>
                  )}
                  <span className="tabular">{formatDateTime(run.updated_at)}</span>
                </div>
              </div>

              <div className="run-list-right">
                <div className="mini-stages" aria-label="三阶段进度">
                  {stages.map((st) => {
                    const stStatus = stageStatus(run, st);
                    const stInfo = statusInfo(stStatus);
                    return (
                      <span key={st} className={`mini-stage-seg ${stInfo.tone}`}>
                        <span className="dot" aria-hidden="true" />
                        <span>{shortStageLabel[st]}</span>
                      </span>
                    );
                  })}
                </div>
                <span className={`badge ${state.tone}`}>
                  <span className="badge-dot" aria-hidden="true" />
                  {state.label}
                </span>
              </div>

              <span className="run-list-arrow" aria-hidden="true">
                <IconChevronRight size={17} />
              </span>
            </button>
          );
        })}
      </section>

      <section className="panel" ref={envSection} aria-labelledby="env-heading">
        <div className="env-card-header">
          <button
            type="button"
            className="env-toggle-btn"
            aria-expanded={envOpen}
            onClick={() => setEnvOpen((open) => !open)}
          >
            {envOpen ? <IconChevronDown size={16} /> : <IconChevronRight size={16} />}
            <span id="env-heading">环境检查</span>
            {doctor && (
              <span className={`badge ${envHealthy ? "good" : "warning"}`}>
                <span className="badge-dot" aria-hidden="true" />
                {doctor.git_ok ? `Git 正常 · ${doctor.orig_branch ?? "HEAD"}` : "Git 待检查"}
              </span>
            )}
          </button>
          <button
            type="button"
            className="secondary compact"
            onClick={() => {
              setEnvOpen(true);
              setDoctorVersion((version) => version + 1);
            }}
          >
            <IconRefresh size={13} />
            <span>重新检查</span>
          </button>
        </div>

        {envOpen && (
          <div className="env-body">
            {doctor && !doctor.git_ok && <p className="notice warning">{doctor.git_detail}</p>}
            {doctorError && (
              <p className="notice danger" role="alert">
                {doctorError}
              </p>
            )}
            {!doctor && !doctorError && <p className="muted">正在读取预检结果…</p>}
            {doctor && (
              <div className="table-wrap" style={{ marginTop: 0 }}>
                <table>
                  <thead>
                    <tr>
                      <th>Agent</th>
                      <th>版本</th>
                      <th>认证状态</th>
                      <th>只读模式</th>
                      <th>结构化输出</th>
                      <th>会话续聊</th>
                      <th>实时进度</th>
                    </tr>
                  </thead>
                  <tbody>
                    {doctor.adapters.map((agent) => (
                      <tr key={agent.cli_name}>
                        <td>
                          <strong className="mono">{agent.cli_name}</strong>
                        </td>
                        <td className="mono">{agent.installed ? agent.cli_version : <span className="muted">未安装</span>}</td>
                        <td>
                          {agent.authenticated ? (
                            <span className="badge good">
                              <span className="badge-dot" aria-hidden="true" />
                              已认证
                            </span>
                          ) : (
                            <span className="muted">{agent.auth_detail}</span>
                          )}
                        </td>
                        <td>
                          {agent.read_only_enforced ? (
                            <span className="cap-yes">
                              <IconCheck size={14} /> 支持
                            </span>
                          ) : (
                            <span className="cap-no">—</span>
                          )}
                        </td>
                        <td>
                          {agent.structured_output ? (
                            <span className="cap-yes">
                              <IconCheck size={14} /> 支持
                            </span>
                          ) : (
                            <span className="cap-no">—</span>
                          )}
                        </td>
                        <td>
                          {agent.session_resume ? (
                            <span className="cap-yes">
                              <IconCheck size={14} /> 支持
                            </span>
                          ) : (
                            <span className="cap-no">—</span>
                          )}
                        </td>
                        <td>
                          {agent.stream_progress ? (
                            <span className="cap-yes">
                              <IconCheck size={14} /> 支持
                            </span>
                          ) : (
                            <span className="cap-no">—</span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        )}
      </section>
    </div>
  );
}
