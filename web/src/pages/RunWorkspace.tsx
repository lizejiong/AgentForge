import { useEffect, useRef, useState } from "react";
import { api, SSEEvent, TaskDAGItem } from "../api/client";
import { CopyChip } from "../components/CopyChip";
import {
  IconActivity,
  IconCheckCircle,
  IconClock,
  IconClose,
  IconCode,
  IconCpu,
  IconFileText,
  IconGitBranch,
  IconGitDiff,
  IconLayers,
  IconListChecks,
  IconPanelRight,
  IconShield,
} from "../components/Icons";
import { ArtifactDocument } from "../run/ArtifactDocument";
import { GatePanel } from "../run/GatePanel";
import {
  activeSteps,
  artifactForEvent,
  ArtifactItem,
  artifactsForStage,
  describeEvent,
  displayTime,
  draftPaths,
  entryModeLabel,
  eventDetail,
  eventStage,
  formatDuration,
  isStage,
  runTitle,
  Stage,
  stageName,
  stages,
  stageStatus,
  stageSteps,
  statusInfo,
  stepName,
  terminalRun,
} from "../run/model";
import { RunActivity } from "../run/RunActivity";
import { InvocationsView, StageStepsView, TaskWavesView } from "../run/RunDetails";
import { RunDiff, RunFindings } from "../run/RunReview";
import { useRunMonitor } from "../run/useRunMonitor";

interface Selection {
  stage: Stage;
  artifact?: string;
  event?: SSEEvent;
}

type WorkspaceTab = "artifacts" | "steps" | "waves" | "invocations";

function ArtifactIcon({ item }: { item: ArtifactItem }) {
  if (item.kind === "diff") return <IconGitDiff size={13} />;
  if (item.kind === "findings") return <IconShield size={13} />;
  if (item.technical) return <IconCode size={13} />;
  return <IconFileText size={13} />;
}

export function RunWorkspace({ runId }: { runId: string }) {
  const monitor = useRunMonitor(runId);
  const { run } = monitor;
  const [selection, setSelection] = useState<Selection | null>(null);
  const [activeTab, setActiveTab] = useState<WorkspaceTab>("artifacts");
  const [showTech, setShowTech] = useState(false);
  const [railOpen, setRailOpen] = useState(true);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [tasks, setTasks] = useState<TaskDAGItem[]>([]);
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState(false);
  const workspaceCard = useRef<HTMLElement>(null);
  const hasTasks = run?.artifacts_list.includes("impl/tasks.yaml");
  const planUpdated = run?.steps.find((step) => step.step_key === "S2-PlanGate" && step.cycle === run.current_cycle)?.updated_at;

  useEffect(() => {
    if (!hasTasks) return;
    const abort = new AbortController();
    api
      .getTasksDag(runId, abort.signal)
      .then((data) => {
        if (!abort.signal.aborted) setTasks(data.tasks);
      })
      .catch(() => {
        if (!abort.signal.aborted) setTasks([]);
      });
    return () => abort.abort();
  }, [runId, hasTasks, planUpdated]);

  if (!run) {
    return (
      <section className="panel">
        <h1>运行详情</h1>
        {monitor.error ? (
          <>
            <p className="notice warning" role="alert">
              {monitor.error}
            </p>
            <button type="button" className="secondary" onClick={monitor.refresh}>
              重新读取
            </button>
          </>
        ) : (
          <p className="empty-state">正在读取运行状态…</p>
        )}
      </section>
    );
  }

  const current = isStage(run.current_stage) ? run.current_stage : "stage1";
  const stage = selection?.stage ?? current;
  const state = statusInfo(run.status);
  const items = artifactsForStage(run, stage);
  const primary = items.filter((item) => !item.technical);
  const technical = items.filter((item) => item.technical);
  const visibleDraftPaths = draftPaths(run);
  const paused = run.status === "PAUSED_HITL";
  const request = selection?.artifact ?? (paused && stage === current ? visibleDraftPaths[0] : undefined);
  const selected = items.find((item) => item.id === request) ?? primary[0] ?? items[0];
  const latestEvent = monitor.milestones.at(-1);
  const currentActivity = latestEvent ? describeEvent(latestEvent, tasks) : null;
  const event = selection?.event;
  const eventInfo = event ? describeEvent(event, tasks) : null;
  const currentSteps = activeSteps(run);
  const canResume = (run.status === "ESCALATED" || run.status === "FAILED") && !run.lock.locked;
  const canCancel = ["INIT", "RUNNING", "PAUSED_HITL", "ESCALATED", "CANCEL_PENDING_CLEANUP"].includes(run.status);
  const currentPause = paused || canResume || run.status === "CANCEL_PENDING_CLEANUP";
  const pauseMessage =
    currentPause &&
    [run.pause_context.reconcile_message, run.pause_context.message, run.pause_context.error].find(
      (message): message is string => typeof message === "string" && message.length > 0,
    );
  const currentStageSteps = stageSteps(run, stage);
  const completedStageSteps = currentStageSteps.filter((step) => step.status === "COMPLETED").length;
  const stepUpdated = currentStageSteps.reduce((latest, step) => (latest < step.updated_at ? step.updated_at : latest), "");
  const revision = [run.updated_at, stepUpdated, run.submitted_commit_sha, run.verified_commit_sha].join("/");
  const activeLabel = currentSteps.map((step) => stepName(step.step_key, tasks)).join("、");
  const currentLabel = activeLabel || (currentPause && run.current_step ? stepName(run.current_step, tasks) : "");
  const latestCommit = run.verified_commit_sha || run.submitted_commit_sha;
  const effectiveTab: WorkspaceTab =
    activeTab === "waves" && !(stage === "stage2" && tasks.length > 0)
      ? "artifacts"
      : activeTab === "invocations" && !run.invocations.length
        ? "artifacts"
        : activeTab;
  const techExpanded = showTech || Boolean(selected?.technical);

  const selectStage = (nextStage: Stage) => {
    setSelection(nextStage === current ? null : { stage: nextStage });
    setShowTech(false);
  };

  const inspect = (entry: SSEEvent) => {
    const target =
      eventStage(entry) ??
      (entry.event_type === "run.created" && run.planned_stages?.[0] && isStage(run.planned_stages[0])
        ? run.planned_stages[0]
        : current);
    const path =
      entry.event_type === "run.completed" && target === "stage3"
        ? "verify/acceptance-report.md"
        : artifactForEvent(entry);
    setSelection({ stage: target, artifact: path, event: entry });
    setActiveTab("artifacts");
    workspaceCard.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  };

  const editDraft = (path: string, value: string | undefined) => {
    setDrafts((records) => {
      if (value !== undefined) return { ...records, [path]: value };
      const next = { ...records };
      delete next[path];
      return next;
    });
  };

  const afterSave = (path: string, content: string) => {
    setDrafts((records) => {
      if (records[path] !== content) return records;
      const next = { ...records };
      delete next[path];
      return next;
    });
    monitor.refresh();
  };

  const runAction = async (action: () => Promise<unknown>) => {
    if (busy) return;
    setBusy(true);
    setActionError("");
    try {
      await action();
      monitor.refresh();
    } catch (cause) {
      setActionError((cause as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="run-workspace">
      <header className="panel run-hero">
        <div className="run-hero-top">
          <div className="run-heading">
            <div className="run-eyebrow">
              <span>{run.project_name || run.project_id}</span>
              <span className="eyebrow-sep">·</span>
              <span>{entryModeLabel[run.entry_mode] ?? run.entry_mode}</span>
              <span className="eyebrow-sep">·</span>
              <span>{run.hitl_mode === "auto" ? "自动流转" : "人工审批"}</span>
              <span className="eyebrow-sep">·</span>
              <span className="tabular">第 {run.current_cycle} 轮</span>
            </div>
            <div className="run-title-row">
              <h1>{runTitle(run)}</h1>
              <span role="status" className={`badge ${state.tone}`}>
                <span className="badge-dot" aria-hidden="true" />
                {state.label}
              </span>
            </div>
            <div className="run-meta-chips">
              <CopyChip text={run.run_id} label={`复制 Run ID ${run.run_id}`} />
              {run.integration_branch && (
                <span className="meta-chip-branch">
                  <IconGitBranch size={13} className="muted" />
                  <CopyChip text={run.integration_branch} label={`复制分支 ${run.integration_branch}`} />
                </span>
              )}
            </div>
          </div>

          <div className="run-actions">
            {paused && (
              <a className="button primary" href="#run-gate" onClick={() => setSelection(null)}>
                处理门禁
              </a>
            )}
            {canResume && (
              <button
                type="button"
                className="primary"
                disabled={busy}
                onClick={() => runAction(() => api.resume(runId))}
              >
                继续运行
              </button>
            )}
            {canCancel && (
              <button
                type="button"
                className="danger-btn"
                disabled={busy}
                onClick={() => runAction(() => api.cancel(runId))}
              >
                {run.status === "CANCEL_PENDING_CLEANUP" ? "复查清理" : "取消运行"}
              </button>
            )}
            <button
              type="button"
              className="secondary desktop-rail-toggle"
              aria-pressed={railOpen}
              onClick={() => setRailOpen((open) => !open)}
              title={railOpen ? "收起右侧动态栏，扩大阅读空间" : "展开右侧动态栏"}
            >
              <IconPanelRight size={15} />
              <span>{railOpen ? "收起动态" : "展开动态"}</span>
            </button>
          </div>
        </div>

        <div className="run-telemetry">
          <div className="telemetry-items">
            {currentLabel && !terminalRun(run.status) && (
              <span className="telemetry-item">
                <span>{currentPause ? "当前门禁" : "当前步骤"}</span>
                <strong>{currentLabel}</strong>
              </span>
            )}
            <span className="telemetry-item">
              <IconClock size={13} />
              <span>耗时</span>
              <strong>{formatDuration(run.cost.total_duration_ms)}</strong>
            </span>
            <span className="telemetry-item">
              <IconCpu size={13} />
              <span>调用</span>
              <strong>{run.cost.invocation_count} 次</strong>
            </span>
            {run.cost.total_cost_usd > 0 && (
              <span className="telemetry-item">
                <span>费用</span>
                <strong>${run.cost.total_cost_usd.toFixed(4)}</strong>
              </span>
            )}
            {latestCommit && (
              <span className="telemetry-item">
                <span>最新提交</span>
                <CopyChip text={latestCommit} display={latestCommit.slice(0, 8)} />
              </span>
            )}
          </div>
          {(stage !== current || Boolean(selection?.event)) && (
            <button type="button" className="text-button" onClick={() => setSelection(null)}>
              回到当前阶段
            </button>
          )}
        </div>
      </header>

      <nav className="stage-nav" aria-label="运行阶段">
        {stages.map((item, idx) => {
          const phase = statusInfo(stageStatus(run, item));
          const stepsInStage = stageSteps(run, item);
          const doneInStage = stepsInStage.filter((s) => s.status === "COMPLETED").length;
          const stageArtifactsCount = artifactsForStage(run, item).length;
          return (
            <button
              type="button"
              className="stage-card"
              key={item}
              aria-pressed={item === stage}
              onClick={() => selectStage(item)}
            >
              <span className="stage-card-left">
                <span className="stage-index">0{idx + 1}</span>
                <span className="stage-card-info">
                  <strong>{stageName[item]}</strong>
                  <span className={`stage-state ${phase.tone}`}>
                    <span aria-hidden="true" />
                    {phase.label}
                  </span>
                </span>
              </span>
              <span className="stage-card-meta">
                {stepsInStage.length > 0
                  ? `${doneInStage}/${stepsInStage.length} 步`
                  : stageArtifactsCount > 0
                    ? `${stageArtifactsCount} 项产物`
                    : "—"}
              </span>
            </button>
          );
        })}
      </nav>

      {pauseMessage && (
        <p className="notice warning" role="status">
          {pauseMessage}
        </p>
      )}
      {run.lock.possibly_stuck && (
        <p className="notice warning" role="status">
          执行器心跳已超时，运行可能卡住。
        </p>
      )}
      {monitor.error && (
        <p className="notice warning" role="status">
          暂时无法刷新运行状态。{monitor.error}
        </p>
      )}
      {actionError && (
        <p className="notice danger" role="alert">
          {actionError}
        </p>
      )}

      <div className="mobile-activity-bar">
        <span className="inline-actions" style={{ gap: 6 }}>
          <IconActivity size={14} className="muted" />
          <span className="muted">最近动态：</span>
          <strong>{currentActivity?.title ?? "等待运行事件"}</strong>
        </span>
        <a href="#run-activity">查看动态</a>
      </div>

      <div className={`run-columns ${railOpen ? "" : "rail-hidden"}`.trim()}>
        <div className="run-content">
          {paused && (
            <GatePanel
              key={run.current_cycle + ":" + run.current_step + ":" + run.updated_at}
              run={run}
              hasUnsavedDraft={visibleDraftPaths.some((path) => drafts[path] !== undefined)}
              onRefresh={monitor.refresh}
            />
          )}

          <section className="panel workspace-card" ref={workspaceCard} aria-label="阶段工作区">
            <div className="workspace-tabs">
              <div className="tab-list" role="tablist" aria-label="工作区视图">
                <button
                  type="button"
                  role="tab"
                  className="workspace-tab"
                  aria-selected={effectiveTab === "artifacts"}
                  onClick={() => setActiveTab("artifacts")}
                >
                  <IconFileText size={14} />
                  <span>阶段产物</span>
                  <span className="tab-count">{items.length}</span>
                </button>
                <button
                  type="button"
                  role="tab"
                  className="workspace-tab"
                  aria-selected={effectiveTab === "steps"}
                  onClick={() => setActiveTab("steps")}
                >
                  <IconListChecks size={14} />
                  <span>阶段步骤</span>
                  <span className="tab-count">
                    {completedStageSteps}/{currentStageSteps.length}
                  </span>
                </button>
                {stage === "stage2" && tasks.length > 0 && (
                  <button
                    type="button"
                    role="tab"
                    className="workspace-tab"
                    aria-selected={effectiveTab === "waves"}
                    onClick={() => setActiveTab("waves")}
                  >
                    <IconLayers size={14} />
                    <span>任务波次</span>
                    <span className="tab-count">{tasks.length}</span>
                  </button>
                )}
                {run.invocations.length > 0 && (
                  <button
                    type="button"
                    role="tab"
                    className="workspace-tab"
                    aria-selected={effectiveTab === "invocations"}
                    onClick={() => setActiveTab("invocations")}
                  >
                    <IconCpu size={14} />
                    <span>Agent 调用</span>
                    <span className="tab-count">{run.cost.invocation_count}</span>
                  </button>
                )}
              </div>

              <div className="workspace-tab-meta">
                {stage === "stage3" && run.report_valid !== null && (
                  <span
                    className={`badge ${run.report_valid ? "good" : "warning"}`}
                    role="status"
                    title={run.report_validity_detail ?? undefined}
                  >
                    {run.report_valid ? <IconCheckCircle size={13} /> : <span className="badge-dot" aria-hidden="true" />}
                    <span>{run.report_valid ? "验收报告有效" : "验收报告已过期"}</span>
                  </span>
                )}
              </div>
            </div>

            <div className="workspace-body">
              {effectiveTab === "artifacts" && (
                <>
                  {stage === "stage3" && run.report_valid === false && run.report_validity_detail && (
                    <p className="notice warning" role="status" style={{ marginTop: 0, marginBottom: 12 }}>
                      验收报告已过期 · {run.report_validity_detail}
                    </p>
                  )}

                  {(primary.length > 0 || technical.length > 0) && (
                    <div className="artifact-bar">
                      <div className="artifact-strip" role="group" aria-label="阶段产物切换">
                        {primary.map((item) => {
                          const isDraft = visibleDraftPaths.includes(item.id);
                          return (
                            <button
                              type="button"
                              className="artifact-pill"
                              key={item.id}
                              aria-pressed={selected?.id === item.id}
                              onClick={() => setSelection({ stage, artifact: item.id })}
                              title={item.kind === "file" ? item.id : item.title}
                            >
                              <ArtifactIcon item={item} />
                              <span>{item.title}</span>
                              {isDraft && <span className="draft-dot" title="待审批草稿" aria-label="待审批草稿" />}
                            </button>
                          );
                        })}

                        {technical.length > 0 && (
                          <button
                            type="button"
                            className="artifact-pill tech"
                            aria-expanded={techExpanded}
                            aria-pressed={techExpanded}
                            onClick={() => setShowTech((open) => !open)}
                          >
                            <IconCode size={13} />
                            <span>原始产物 ({technical.length})</span>
                          </button>
                        )}
                      </div>

                      {technical.length > 0 && techExpanded && (
                        <div className="tech-strip" role="group" aria-label="原始产物列表">
                          <span className="tech-strip-label">源码/数据</span>
                          {technical.map((item) => (
                            <button
                              type="button"
                              className="artifact-pill tech"
                              key={item.id}
                              aria-pressed={selected?.id === item.id}
                              onClick={() => setSelection({ stage, artifact: item.id })}
                              title={item.id}
                            >
                              <span>{item.title}</span>
                            </button>
                          ))}
                        </div>
                      )}
                    </div>
                  )}

                  {event && eventInfo && (
                    <div className={`notice event-context-bar ${eventInfo.tone}`} aria-live="polite">
                      <div className="event-context-body">
                        <strong>
                          {displayTime(event.ts)} · {eventInfo.title}
                        </strong>
                        {eventDetail(event) && <p>{eventDetail(event)}</p>}
                      </div>
                      <button
                        type="button"
                        className="ghost icon-btn"
                        aria-label="关闭事件提示"
                        onClick={() => setSelection({ stage, artifact: selected?.id })}
                      >
                        <IconClose size={14} />
                      </button>
                    </div>
                  )}

                  {!selected && (
                    <p className="empty-state">
                      {stageStatus(run, stage) === "SKIPPED"
                        ? "该运行入口跳过了这个阶段。"
                        : "这个阶段的产物会在生成后显示。"}
                    </p>
                  )}

                  {selected?.kind === "file" && (
                    <ArtifactDocument
                      key={selected.id}
                      runId={runId}
                      title={selected.title}
                      path={selected.id}
                      revision={revision}
                      draft={drafts[selected.id]}
                      onEdit={(value) => editDraft(selected.id, value)}
                      onSaved={(value) => afterSave(selected.id, value)}
                    />
                  )}
                  {selected?.kind === "diff" && <RunDiff runId={runId} revision={revision} />}
                  {selected?.kind === "findings" && (
                    <RunFindings run={run} revision={revision} onRefresh={monitor.refresh} />
                  )}
                </>
              )}

              {effectiveTab === "steps" && <StageStepsView run={run} stage={stage} tasks={tasks} />}
              {effectiveTab === "waves" && <TaskWavesView run={run} tasks={tasks} />}
              {effectiveTab === "invocations" && <InvocationsView run={run} tasks={tasks} />}
            </div>
          </section>
        </div>

        {railOpen && (
          <RunActivity
            events={monitor.milestones}
            raw={monitor.raw}
            stream={monitor.stream}
            finished={terminalRun(run.status)}
            selectedSeq={event?.seq}
            tasks={tasks}
            onInspect={inspect}
            onReconnect={monitor.reconnect}
          />
        )}
      </div>
    </div>
  );
}
