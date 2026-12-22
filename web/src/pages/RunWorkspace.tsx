import { useState } from "react";
import { api } from "../api/client";
import { CopyChip } from "../components/CopyChip";
import {
  IconClock,
  IconCpu,
  IconGitBranch,
  IconPanelRight,
  IconRefresh,
} from "../components/Icons";
import {
  activeSteps,
  artifactsForStage,
  entryModeLabel,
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
import { RunStageBody } from "../run/RunStageView";
import { StageNav } from "../run/StageNav";
import { useRunMonitor } from "../run/useRunMonitor";

export function RunWorkspace({ runId }: { runId: string }) {
  const monitor = useRunMonitor(runId);
  const { run } = monitor;
  const [selectedStage, setSelectedStage] = useState<Stage | null>(null);
  const [railOpen, setRailOpen] = useState(true);
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState(false);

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
  const stage = selectedStage ?? current;
  const state = statusInfo(run.status === "COMPLETED" && run.report_valid === false ? "STALE" : run.status);
  const paused = run.status === "PAUSED_HITL";
  const currentSteps = activeSteps(run);
  const interruptedRestart =
    (run.status === "RUNNING" && !run.lock.locked) ||
    run.pause_reason === "SERVER_RESTARTED" ||
    Boolean(run.pause_context?.interrupted_by_restart);
  const canResume =
    (run.status === "ESCALATED" || run.status === "FAILED" || run.status === "RUNNING") &&
    !run.lock.locked;
  const canReverify =
    run.status === "COMPLETED" &&
    run.report_valid === false &&
    (run.planned_stages ?? []).includes("stage3") &&
    !run.lock.locked;
  const canCancel = ["INIT", "RUNNING", "PAUSED_HITL", "ESCALATED", "CANCEL_PENDING_CLEANUP"].includes(run.status);
  const currentPause = paused || canResume || run.status === "CANCEL_PENDING_CLEANUP";
  const activeLabel = currentSteps.map((step) => stepName(step.step_key)).join("、");
  const currentLabel = activeLabel || (currentPause && run.current_step ? stepName(run.current_step) : "");
  const latestCommit = run.verified_commit_sha || run.submitted_commit_sha;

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

  const navItems = stages.map((item) => {
    const phase = statusInfo(stageStatus(run, item));
    const stepsInStage = stageSteps(run, item);
    const doneInStage = stepsInStage.filter((s) => s.status === "COMPLETED").length;
    const stageArtifactsCount = artifactsForStage(run, item).length;
    return {
      id: item,
      title: stageName[item],
      tone: phase.tone,
      statusLabel: phase.label,
      meta:
        stepsInStage.length > 0
          ? `${doneInStage}/${stepsInStage.length} 步`
          : stageArtifactsCount > 0
            ? `${stageArtifactsCount} 项产物`
            : "—",
    };
  });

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
              <a className="button primary" href="#run-gate" onClick={() => setSelectedStage(null)}>
                处理门禁
              </a>
            )}
            {canReverify && (
              <button
                type="button"
                className="primary"
                disabled={busy}
                onClick={() => runAction(() => api.reverify(runId))}
              >
                <IconRefresh size={14} />
                <span>重新验收</span>
              </button>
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
          {stage !== current && (
            <button type="button" className="text-button" onClick={() => setSelectedStage(null)}>
              回到当前阶段
            </button>
          )}
        </div>
      </header>

      {interruptedRestart && (
        <p className="notice warning" role="status">
          {String(
            run.pause_context?.message ||
              "检测到该运行已释放执行锁（可能因服务重启或进程中断）。请点击右上角「继续运行」自动对账并断点恢复。",
          )}
        </p>
      )}

      {actionError && (
        <p className="notice danger" role="alert">
          {actionError}
        </p>
      )}

      <StageNav
        items={navItems}
        selected={stage}
        onSelect={(next) => setSelectedStage(next === current ? null : next)}
        ariaLabel="运行阶段"
      />

      <RunStageBody
        runId={runId}
        monitor={monitor}
        stage={stage}
        railOpen={railOpen}
        onSelectStage={(next) => setSelectedStage(next === current ? null : next)}
      />
    </div>
  );
}
