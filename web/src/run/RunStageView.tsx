import { useEffect, useRef, useState } from "react";
import { api, RunSnapshot, SSEEvent, TaskDAGItem } from "../api/client";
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
  IconRefresh,
  IconShield,
} from "../components/Icons";
import { ArtifactDocument } from "./ArtifactDocument";
import { GatePanel, Stage3EscalatedPanel } from "./GatePanel";
import {
  artifactForEvent,
  ArtifactItem,
  artifactsForStage,
  describeEvent,
  displayTime,
  draftPaths,
  eventDetail,
  eventStage,
  formatDuration,
  isStage,
  Stage,
  stageStatus,
  stageSteps,
  statusInfo,
  terminalRun,
} from "./model";
import { RunActivity } from "./RunActivity";
import { InvocationsView, StageStepsView, TaskWavesView } from "./RunDetails";
import { RunCoverageCard } from "../review/RunCoverageCard";
import { RunReviewPanel } from "./RunReviewPanel";
import { RunDiff, RunFindings } from "./RunReview";
import { RunAcceptanceView, RunTestReportView } from "./RunVerificationViews";
import { useRunMonitor } from "./useRunMonitor";

type RunMonitor = ReturnType<typeof useRunMonitor>;

type WorkspaceTab = "artifacts" | "steps" | "waves" | "invocations";

function ArtifactIcon({ item }: { item: ArtifactItem }) {
  if (item.kind === "diff") return <IconGitDiff size={13} />;
  if (item.kind === "findings") return <IconShield size={13} />;
  if (item.kind === "acceptance") return <IconCheckCircle size={13} />;
  if (item.kind === "tests") return <IconListChecks size={13} />;
  if (item.technical) return <IconCode size={13} />;
  return <IconFileText size={13} />;
}

export interface RunStageBodyProps {
  runId: string;
  monitor: RunMonitor;
  stage: Stage;
  railOpen: boolean;
  onSelectStage?: (stage: Stage) => void;
  onActionDone?: () => void;
  embedded?: boolean;
  repoLabel?: string;
  acDescriptions?: Record<string, string>;
  externalArtifact?: string;
  externalEvent?: SSEEvent;
  onClearExternalEvent?: () => void;
}

export function RunStageBody({
  runId,
  monitor,
  stage,
  railOpen,
  onSelectStage,
  onActionDone,
  embedded = false,
  repoLabel,
  acDescriptions,
  externalArtifact,
  externalEvent,
  onClearExternalEvent,
}: RunStageBodyProps) {
  const { run } = monitor;
  const [selectedArtifact, setSelectedArtifact] = useState<string | undefined>(externalArtifact);
  const [focusDiffFile, setFocusDiffFile] = useState<string | undefined>(undefined);
  const [selectedEvent, setSelectedEvent] = useState<SSEEvent | undefined>(externalEvent);
  const [activeTab, setActiveTab] = useState<WorkspaceTab>("artifacts");
  const [showTech, setShowTech] = useState(false);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [tasks, setTasks] = useState<TaskDAGItem[]>([]);
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState(false);
  const workspaceCard = useRef<HTMLElement>(null);

  useEffect(() => {
    setSelectedArtifact(externalArtifact);
    setShowTech(false);
  }, [stage, externalArtifact]);

  useEffect(() => {
    setSelectedEvent(externalEvent);
  }, [externalEvent]);

  const hasTasks = run?.artifacts_list.includes("impl/tasks.yaml");
  const planUpdated = run?.steps.find(
    (step) => step.step_key === "S2-PlanGate" && step.cycle === run.current_cycle,
  )?.updated_at;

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
  const items = artifactsForStage(run, stage);
  const primary = items.filter((item) => !item.technical);
  const technical = items.filter((item) => item.technical);
  const visibleDraftPaths = draftPaths(run);
  const paused = run.status === "PAUSED_HITL";
  const request = selectedArtifact ?? (paused && stage === current ? visibleDraftPaths[0] : undefined);
  const selected = items.find((item) => item.id === request) ?? primary[0] ?? items[0];
  const latestEvent = monitor.milestones.at(-1);
  const currentActivity = latestEvent ? describeEvent(latestEvent, tasks) : null;
  const eventInfo = selectedEvent ? describeEvent(selectedEvent, tasks) : null;
  const canResume = (run.status === "ESCALATED" || run.status === "FAILED") && !run.lock.locked;
  const canSendBackStage3 =
    run.status === "ESCALATED" &&
    run.current_stage === "stage3" &&
    run.entry_mode !== "verify" &&
    !run.lock.locked;
  const canReverify =
    run.status === "COMPLETED" &&
    run.report_valid === false &&
    (run.planned_stages ?? []).includes("stage3") &&
    !run.lock.locked;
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
  const effectiveTab: WorkspaceTab =
    activeTab === "waves" && !(stage === "stage2" && tasks.length > 0)
      ? "artifacts"
      : activeTab === "invocations" && !run.invocations.length
        ? "artifacts"
        : activeTab;
  const techExpanded = showTech || Boolean(selected?.technical);
  const runState = statusInfo(run.status === "COMPLETED" && run.report_valid === false ? "STALE" : run.status);

  const refreshAll = () => {
    monitor.refresh();
    onActionDone?.();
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
    if (target !== stage && onSelectStage) {
      onSelectStage(target);
    }
    setSelectedArtifact(path);
    setSelectedEvent(entry);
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
    refreshAll();
  };

  const runAction = async (action: () => Promise<unknown>) => {
    if (busy) return;
    setBusy(true);
    setActionError("");
    try {
      await action();
      refreshAll();
    } catch (cause) {
      setActionError((cause as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const latestCommit = run.verified_commit_sha || run.submitted_commit_sha;

  return (
    <div className="run-stage-shell">
      {embedded && (
        <div className="panel embedded-run-bar">
          <div className="embedded-run-meta">
            <strong>{repoLabel || run.project_name || run.project_id}</strong>
            <span className={`badge ${runState.tone}`}>
              <span className="badge-dot" aria-hidden="true" />
              {runState.label}
            </span>
            {run.integration_branch && (
              <span className="meta-chip-branch">
                <IconGitBranch size={13} className="muted" />
                <CopyChip text={run.integration_branch} label={`复制分支 ${run.integration_branch}`} />
              </span>
            )}
            {latestCommit && (
              <span className="telemetry-item">
                <span>{run.verified_commit_sha ? "受验提交" : "当前提交"}</span>
                <CopyChip text={latestCommit} display={latestCommit.slice(0, 8)} />
              </span>
            )}
            {run.cost.total_duration_ms > 0 && (
              <span className="telemetry-item">
                <IconClock size={12} />
                <strong>{formatDuration(run.cost.total_duration_ms)}</strong>
              </span>
            )}
            {run.cost.invocation_count > 0 && (
              <span className="telemetry-item">
                <IconCpu size={12} />
                <strong>{run.cost.invocation_count} 次调用</strong>
              </span>
            )}
          </div>
          <div className="inline-actions">
            {canReverify && (
              <button
                type="button"
                className="primary compact"
                disabled={busy}
                onClick={() => runAction(() => api.reverify(runId))}
              >
                <IconRefresh size={13} />
                <span>重新验收本仓</span>
              </button>
            )}
            {canSendBackStage3 && (
              <button
                type="button"
                className="primary compact"
                disabled={busy}
                onClick={() => runAction(() => api.reject(runId, ""))}
              >
                一键打回修复
              </button>
            )}
            {canResume && (
              <button
                type="button"
                className={canSendBackStage3 ? "secondary compact" : "primary compact"}
                disabled={busy}
                onClick={() => runAction(() => api.resume(runId))}
              >
                继续运行
              </button>
            )}
            {canCancel && (
              <button
                type="button"
                className="danger-btn compact"
                disabled={busy}
                onClick={() => runAction(() => api.cancel(runId))}
              >
                {run.status === "CANCEL_PENDING_CLEANUP" ? "复查清理" : "取消运行"}
              </button>
            )}
          </div>
        </div>
      )}

      {!embedded && ["COMPLETED", "FAILED", "CANCELED", "ESCALATED"].includes(run.status) && (
        run.requirement_id ? (
          <RunCoverageCard key={runId} runId={runId} requirementId={run.requirement_id} />
        ) : (
          <RunReviewPanel key={runId} run={run} />
        )
      )}

      {pauseMessage && !canSendBackStage3 && (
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
              onRefresh={refreshAll}
            />
          )}
          {canSendBackStage3 && stage === "stage3" && (
            <Stage3EscalatedPanel
              key={run.current_cycle + ":" + run.current_step + ":" + run.updated_at}
              run={run}
              onRefresh={refreshAll}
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
                    <span>AI 执行记录</span>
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
                  {stage === "stage3" && run.report_valid === false && (
                    <div className="notice warning stale-banner" role="status" style={{ marginTop: 0, marginBottom: 12 }}>
                      <div className="form-row-inline">
                        <span>验收报告已过期{run.report_validity_detail ? ` · ${run.report_validity_detail}` : ""}</span>
                        {canReverify && (
                          <button
                            type="button"
                            className="primary compact"
                            disabled={busy}
                            onClick={() => runAction(() => api.reverify(runId))}
                          >
                            <IconRefresh size={13} />
                            <span>重新验收本仓</span>
                          </button>
                        )}
                      </div>
                    </div>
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
                              onClick={() => {
                                setSelectedArtifact(item.id);
                                setSelectedEvent(undefined);
                              }}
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
                          <span className="tech-strip-label">技术产物</span>
                          {technical.map((item) => (
                            <button
                              type="button"
                              className="artifact-pill tech"
                              key={item.id}
                              aria-pressed={selected?.id === item.id}
                              onClick={() => {
                                setSelectedArtifact(item.id);
                                setSelectedEvent(undefined);
                              }}
                              title={item.id}
                            >
                              <span>{item.title}</span>
                            </button>
                          ))}
                        </div>
                      )}
                    </div>
                  )}

                  {selectedEvent && eventInfo && (
                    <div className={`notice event-context-bar ${eventInfo.tone}`} aria-live="polite">
                      <div className="event-context-body">
                        <strong>
                          {displayTime(selectedEvent.ts)} · {eventInfo.title}
                        </strong>
                        {eventDetail(selectedEvent) && <p>{eventDetail(selectedEvent)}</p>}
                      </div>
                      <button
                        type="button"
                        className="ghost icon-btn"
                        aria-label="关闭事件提示"
                        onClick={() => {
                          setSelectedEvent(undefined);
                          onClearExternalEvent?.();
                        }}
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
                  {selected?.kind === "acceptance" && (
                    <RunAcceptanceView
                      runId={runId}
                      revision={revision}
                      acDescriptions={acDescriptions}
                      onJumpToTests={() => setSelectedArtifact("$tests")}
                    />
                  )}
                  {selected?.kind === "tests" && (
                    <RunTestReportView runId={runId} revision={revision} />
                  )}
                  {selected?.kind === "diff" && (
                    <RunDiff runId={runId} revision={revision} focusFile={focusDiffFile} />
                  )}
                  {selected?.kind === "findings" && (
                    <RunFindings
                      run={run}
                      revision={revision}
                      onRefresh={refreshAll}
                      onOpenFile={(file) => {
                        setFocusDiffFile(file);
                        setSelectedArtifact("$diff");
                      }}
                    />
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
            selectedSeq={selectedEvent?.seq}
            tasks={tasks}
            onInspect={inspect}
            onReconnect={monitor.reconnect}
          />
        )}
      </div>
    </div>
  );
}

export function EmbeddedRunStageView({
  runId,
  stage,
  railOpen,
  repoLabel,
  acDescriptions,
  initialArtifact,
  onSelectStage,
  onActionDone,
  onRunSnapshot,
}: {
  runId: string;
  stage: Stage;
  railOpen: boolean;
  repoLabel?: string;
  acDescriptions?: Record<string, string>;
  initialArtifact?: string;
  onSelectStage?: (stage: Stage) => void;
  onActionDone?: () => void;
  onRunSnapshot?: (run: RunSnapshot) => void;
}) {
  const monitor = useRunMonitor(runId);
  useEffect(() => {
    if (monitor.run && onRunSnapshot) onRunSnapshot(monitor.run);
  }, [monitor.run, onRunSnapshot]);

  return (
    <RunStageBody
      runId={runId}
      monitor={monitor}
      stage={stage}
      railOpen={railOpen}
      embedded
      repoLabel={repoLabel}
      acDescriptions={acDescriptions}
      externalArtifact={initialArtifact}
      onSelectStage={onSelectStage}
      onActionDone={onActionDone}
    />
  );
}
