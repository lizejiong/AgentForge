import { useCallback, useEffect, useMemo, useState } from "react";
import {
  requirementsApi,
  type DeliveryPlan,
  type RepositoryProgress,
  type RequirementEntryMode,
  type RequirementLifecycleStatus,
  type RequirementStatus,
} from "../api/requirements";
import { CopyChip } from "../components/CopyChip";
import {
  IconActivity,
  IconGitBranch,
  IconPanelRight,
} from "../components/Icons";
import { AcceptanceStageView } from "../requirements/AcceptanceStageView";
import { PlanSpecSection } from "../requirements/PlanSpecSection";
import { useRequirementEvents } from "../requirements/useRequirementEvents";
import {
  describeEvent,
  eventStage,
  formatDateTime,
  Stage,
  stageName,
  statusInfo,
  Tone,
} from "../run/model";
import { RunActivity } from "../run/RunActivity";
import { externalApi } from "../api/external";
import { ExternalReferencesCard } from "../requirements/ExternalReferencesCard";
import { PublicationStatusBar } from "../requirements/PublicationStatusBar";
import { ProdTicketsPanel } from "../requirements/ProdTicketsPanel";
import { EmbeddedRunStageView } from "../run/RunStageView";
import { StageNav, type StageNavItem } from "../run/StageNav";

const requirementBadge: Record<RequirementLifecycleStatus, { label: string; tone: Tone }> = {
  draft: { label: "规格草稿", tone: "neutral" },
  ready: { label: "待执行", tone: "neutral" },
  running: { label: "执行中", tone: "active" },
  waiting: { label: "等待人工处理", tone: "warning" },
  blocked: { label: "待处理", tone: "danger" },
  integration: { label: "待联调", tone: "warning" },
  retest: { label: "待复验", tone: "warning" },
  accepted: { label: "已验收", tone: "good" },
};

function waitingUpstreams(
  repoId: string,
  plan: DeliveryPlan | null,
  repositories: RepositoryProgress[],
): string[] {
  if (!plan) return [];
  const byId = new Map(repositories.map((r) => [r.repo_id, r]));
  return plan.dependencies
    .filter((dep) => dep.consumer === repoId)
    .map((dep) => dep.producer)
    .filter((producer) => byId.get(producer)?.status !== "COMPLETED");
}

function repoStatusLabel(
  repo: RepositoryProgress,
  upstreams: string[],
): { label: string; tone: Tone } {
  if (repo.status === "reference") return { label: "只读参考", tone: "neutral" };
  if (repo.status === "pending") {
    return upstreams.length > 0
      ? { label: `等 ${upstreams.join("、")} 提交`, tone: "neutral" }
      : { label: "待启动", tone: "neutral" };
  }
  if (repo.status === "PAUSED_HITL") return { label: "待人工审批", tone: "warning" };
  return statusInfo(repo.status);
}

const modeDisplayLabel: Record<RequirementEntryMode, string> = {
  standard: "标准交付",
  lite: "快速交付",
  verify: "独立验收",
};

function defaultStageFor(snapshot: RequirementStatus): Stage {
  const entryMode = snapshot.requirement.entry_mode ?? "standard";
  if (entryMode === "verify") return "stage3";
  if (!snapshot.requirement.approved_at || !snapshot.requirement.plan) return "stage1";
  const writable = snapshot.repositories.filter((r) => r.status !== "reference");
  if (!writable.length) return entryMode === "standard" ? "stage1" : "stage2";
  const allPastStage2 = writable.every(
    (r) =>
      r.status === "COMPLETED" ||
      r.status === "STALE" ||
      r.current_stage === "stage3",
  );
  return allPastStage2 ? "stage3" : "stage2";
}

function pickInitialRepo(repositories: RepositoryProgress[]): string | null {
  const writable = repositories.filter((r) => r.status !== "reference");
  const priority =
    writable.find((r) =>
      ["PAUSED_HITL", "ESCALATED", "FAILED", "STALE", "UNAVAILABLE", "CANCEL_PENDING_CLEANUP"].includes(
        r.status,
      ),
    ) ??
    writable.find((r) => ["RUNNING", "MERGING", "INIT"].includes(r.status)) ??
    writable[0] ??
    repositories[0];
  return priority?.repo_id ?? null;
}

export function RequirementWorkspace({
  id,
  openRequirement,
}: {
  id: string;
  openRequirement: (id: string) => void;
}) {
  const [snapshot, setSnapshot] = useState<RequirementStatus | null>(null);
  const [draftPlan, setDraftPlan] = useState<DeliveryPlan | null>(null);
  const [dirty, setDirty] = useState(false);
  const [draftTd, setDraftTd] = useState("");
  const [tdDirty, setTdDirty] = useState(false);
  const [selectedStage, setSelectedStage] = useState<Stage | null>(null);
  const [selectedRepoId, setSelectedRepoId] = useState<string | null>(null);
  const [railPref, setRailPref] = useState<boolean | null>(null);
  const [error, setError] = useState("");
  const [pending, setPending] = useState("");

  const approved = Boolean(snapshot?.requirement.approved_at);
  const status = snapshot?.status;

  const refresh = useCallback(
    async (signal?: AbortSignal) => {
      try {
        const result = await requirementsApi.status(id, signal);
        if (signal?.aborted) return;
        setSnapshot(result);
        setError("");
        setDraftPlan((prev) => {
          if (dirty && !result.requirement.approved_at && prev) return prev;
          return result.requirement.plan;
        });
        setDraftTd((prev) => {
          if (tdDirty && !result.requirement.approved_at) return prev;
          return result.requirement.td_markdown ?? "";
        });
      } catch (cause) {
        if (!signal?.aborted) setError((cause as Error).message);
      }
    },
    [id, dirty, tdDirty],
  );

  useEffect(() => {
    const abort = new AbortController();
    void refresh(abort.signal);
    return () => abort.abort();
  }, [id, refresh]);

  const reqEvents = useRequirementEvents(id, () => {
    void refresh();
  });

  useEffect(() => {
    if (!approved || status === "accepted") return;
    const abort = new AbortController();
    const timer = window.setInterval(() => {
      void refresh(abort.signal);
    }, 3500);
    return () => {
      window.clearInterval(timer);
      abort.abort();
    };
  }, [id, approved, status, refresh]);

  useEffect(() => {
    if (!approved) return;
    const onActive = () => {
      if (document.visibilityState === "visible") {
        void refresh();
      }
    };
    window.addEventListener("focus", onActive);
    document.addEventListener("visibilitychange", onActive);
    return () => {
      window.removeEventListener("focus", onActive);
      document.removeEventListener("visibilitychange", onActive);
    };
  }, [approved, refresh]);

  useEffect(() => {
    const abort = new AbortController();
    let cancelled = false;
    requirementsApi
      .listJobs(id, abort.signal)
      .then(({ jobs }) => {
        if (cancelled) return;
        const active = jobs.find((item) => item.status === "running");
        if (!active) return;
        const labels: Record<string, string> = {
          analyze: "正在分析…",
          td: "正在生成 TD…",
          integration_feedback: "正在分诊联调问题…",
        };
        setPending(labels[active.kind] ?? "正在执行后台任务…");
        void requirementsApi
          .waitForJob(id, active.job_id)
          .then((next) => {
            if (cancelled) return;
            setSnapshot(next);
            setDraftPlan(next.requirement.plan);
            setDirty(false);
            setDraftTd(next.requirement.td_markdown ?? "");
            setTdDirty(false);
          })
          .catch((cause: Error) => {
            if (!cancelled) setError(cause.message);
          })
          .finally(() => {
            if (!cancelled) setPending("");
          });
      })
      .catch(() => {
        // Ignore job query failure on initial mount.
      });
    return () => {
      cancelled = true;
      abort.abort();
    };
  }, [id]);

  const effectiveRepoId = useMemo(() => {
    if (!snapshot) return null;
    if (
      selectedRepoId &&
      snapshot.repositories.some((repo) => repo.repo_id === selectedRepoId)
    ) {
      return selectedRepoId;
    }
    return pickInitialRepo(snapshot.repositories);
  }, [snapshot, selectedRepoId]);

  async function act(
    label: string,
    action: () => Promise<RequirementStatus>,
    clearDirty = false,
  ): Promise<boolean> {
    setPending(label);
    setError("");
    try {
      const next = await action();
      if (next.requirement.requirement_id !== id) {
        openRequirement(next.requirement.requirement_id);
        return true;
      }
      setSnapshot(next);
      if (clearDirty || next.requirement.approved_at) {
        setDraftPlan(next.requirement.plan);
        setDirty(false);
        setDraftTd(next.requirement.td_markdown ?? "");
        setTdDirty(false);
      }
      if (!approved && next.requirement.approved_at) {
        setSelectedStage("stage2");
        setSelectedRepoId(pickInitialRepo(next.repositories));
        window.requestAnimationFrame(() => window.scrollTo(0, 0));
      }
      return true;
    } catch (cause) {
      setError((cause as Error).message);
      return false;
    } finally {
      setPending("");
    }
  }

  if (!snapshot) {
    return (
      <section className="panel">
        <h1>需求详情</h1>
        {error ? (
          <p className="notice danger" role="alert">
            {error}
          </p>
        ) : (
          <p className="empty-state">正在读取需求…</p>
        )}
      </section>
    );
  }

  const { requirement, repositories, integration } = snapshot;
  const entryMode: RequirementEntryMode = requirement.entry_mode ?? "standard";
  const plan = approved ? requirement.plan : draftPlan ?? requirement.plan;
  const currentStage = defaultStageFor(snapshot);
  const stage = selectedStage ?? currentStage;
  const railOpen =
    railPref ??
    !(
      stage === "stage3" &&
      (snapshot.status === "accepted" ||
        snapshot.status === "integration" ||
        snapshot.status === "retest")
    );
  const acDescriptions = Object.fromEntries(
    (plan?.acceptance ?? []).map((ac) => [ac.id, ac.description]),
  );
  const writableRepos = repositories.filter((r) => r.status !== "reference");
  const hasPendingRepos = writableRepos.some((repo) => repo.status === "pending" || repo.status === "INIT");
  const multiRepo = repositories.length > 1;
  const selectedRepo = repositories.find((r) => r.repo_id === effectiveRepoId) ?? null;
  const selectedScope = plan?.repositories.find((r) => r.repo_id === effectiveRepoId) ?? null;
  const selectedCandidate = requirement.candidates.find((r) => r.repo_id === effectiveRepoId) ?? null;
  const selectedLocalAcs =
    plan?.acceptance.filter(
      (ac) => ac.scope === "repository" && ac.repo_ids.includes(effectiveRepoId ?? ""),
    ) ?? [];

  const cross = snapshot.cross_repo_integration;
  const verifiedRepos = writableRepos.filter((r) => r.status === "COMPLETED").length;
  const badge =
    snapshot.status === "draft" && plan
      ? { label: "待批准计划", tone: "warning" as Tone }
      : requirementBadge[snapshot.status];

  // Compute unified 3-stage nav items matching RunWorkspace
  const stage2Done = writableRepos.filter(
    (r) => r.status === "COMPLETED" || r.status === "STALE" || r.current_stage === "stage3",
  ).length;
  const stage2ToneAndLabel = (): { tone: Tone; label: string } => {
    if (!approved) return { tone: "neutral", label: "未开始" };
    if (writableRepos.some((r) => r.current_stage !== "stage3" && ["ESCALATED", "FAILED", "UNAVAILABLE"].includes(r.status))) {
      return { tone: "danger", label: "需要处理" };
    }
    if (writableRepos.some((r) => r.current_stage !== "stage3" && r.status === "PAUSED_HITL")) {
      return { tone: "warning", label: "等待人工处理" };
    }
    if (writableRepos.length > 0 && stage2Done === writableRepos.length) {
      return { tone: "good", label: "已完成" };
    }
    if (writableRepos.some((r) => ["RUNNING", "MERGING", "INIT"].includes(r.status)) || stage2Done > 0) {
      return { tone: "active", label: "进行中" };
    }
    return { tone: "neutral", label: "待启动" };
  };

  const stage3ToneAndLabel = (): { tone: Tone; label: string } => {
    if (!approved) return { tone: "neutral", label: "未开始" };
    if (snapshot.status === "accepted") return { tone: "good", label: "已验收" };
    if (
      cross?.status === "issue_open" ||
      integration.some((c) => c.status === "failed") ||
      writableRepos.some((r) => r.current_stage === "stage3" && ["ESCALATED", "FAILED"].includes(r.status))
    ) {
      return { tone: "danger", label: cross?.status === "issue_open" ? "待确认修复" : "验收受阻" };
    }
    if (writableRepos.some((r) => r.status === "STALE")) {
      return { tone: "warning", label: "仓内待复验" };
    }
    if (writableRepos.some((r) => r.current_stage === "stage3" && r.status === "PAUSED_HITL")) {
      return { tone: "warning", label: "等待人工审批" };
    }
    if (snapshot.status === "retest") return { tone: "warning", label: "待复验" };
    if (snapshot.status === "integration") return { tone: "warning", label: "待联调" };
    if (writableRepos.some((r) => r.current_stage === "stage3" && ["RUNNING", "MERGING"].includes(r.status))) {
      return { tone: "active", label: "审查测试中" };
    }
    if (verifiedRepos > 0) return { tone: "active", label: "进行中" };
    return { tone: "neutral", label: "未开始" };
  };

  const s2 = stage2ToneAndLabel();
  const s3 = stage3ToneAndLabel();
  const navItems: StageNavItem[] = [
    entryMode === "standard"
      ? {
          id: "stage1",
          title: stageName.stage1,
          tone: approved ? "good" : plan ? "warning" : "active",
          statusLabel: approved ? "已批准" : plan ? "待审批" : "待分析",
          meta: plan ? `${plan.acceptance.length} 项验收` : `${requirement.sources.length} 份资料`,
        }
      : {
          id: "stage1",
          title: stageName.stage1,
          tone: "neutral",
          statusLabel: "已跳过",
          meta: modeDisplayLabel[entryMode],
        },
    entryMode === "verify"
      ? {
          id: "stage2",
          title: stageName.stage2,
          tone: "neutral",
          statusLabel: "已跳过",
          meta: "直通验收",
        }
      : {
          id: "stage2",
          title: stageName.stage2,
          tone: s2.tone,
          statusLabel: s2.label,
          meta: approved ? `${stage2Done}/${writableRepos.length} 仓完成` : "—",
        },
    {
      id: "stage3",
      title: stageName.stage3,
      tone: s3.tone,
      statusLabel: s3.label,
      meta:
        cross?.required
          ? `${verifiedRepos}/${writableRepos.length} 仓 · ${cross.status === "passed" ? "联调通过" : cross.status === "issue_open" ? "待修复" : "待联调"}`
          : approved
            ? `${verifiedRepos}/${writableRepos.length} 仓通过`
            : "—",
    },
  ];

  const showRailToggle = true;
  const latestReqEvent = reqEvents.milestones.at(-1);
  const currentReqActivity = latestReqEvent ? describeEvent(latestReqEvent) : null;
  const inspectReqEvent = (entry: (typeof reqEvents.milestones)[number]) => {
    const target = eventStage(entry);
    if (target) setSelectedStage(target);
  };

  const renderRepoSwitcher = () => {
    if (!multiRepo) return null;
    return (
      <div className="repo-switcher" role="tablist" aria-label="切换目标仓库">
        {repositories.map((repo) => {
          const upstreams = waitingUpstreams(repo.repo_id, plan, repositories);
          const state = repoStatusLabel(repo, upstreams);
          const active = repo.repo_id === effectiveRepoId;
          return (
            <button
              key={repo.repo_id}
              type="button"
              role="tab"
              aria-selected={active}
              className="repo-tab"
              onClick={() => setSelectedRepoId(repo.repo_id)}
            >
              <span className="repo-tab-head">
                <IconGitBranch size={13} />
                <strong>{repo.repo_id}</strong>
              </span>
              <span className={`stage-state ${state.tone}`}>
                <span aria-hidden="true" />
                {state.label}
              </span>
            </button>
          );
        })}
      </div>
    );
  };

  const renderSelectedRepoBody = (targetStage: "stage2" | "stage3", initialArtifact?: string) => {
    if (!approved || !plan) {
      return (
        <section className="panel">
          <p className="empty-state">
            需求规格尚未批准。请先在「规格设计」阶段审阅并批准交付计划。
          </p>
          <div style={{ textAlign: "center" }}>
            <button type="button" className="primary" onClick={() => setSelectedStage("stage1")}>
              前往规格设计
            </button>
          </div>
        </section>
      );
    }
    if (!selectedRepo) {
      return (
        <section className="panel">
          <p className="empty-state">当前计划中没有可展示的仓库。</p>
        </section>
      );
    }
    if (selectedRepo.status === "reference") {
      return (
        <section className="panel form-stack">
          <div className="section-heading">
            <h2>{selectedRepo.repo_id} · 只读参考仓库</h2>
            <span className="badge">只读参考</span>
          </div>
          <p className="muted">
            该仓库仅作为只读快照提供给改动仓库参考（不启动修改 Run，也不会改动分支）。
          </p>
          {selectedCandidate && (
            <div className="inline-actions muted">
              <span>基准：{selectedCandidate.base_ref}</span>
              <CopyChip
                text={selectedCandidate.base_commit_sha}
                display={selectedCandidate.base_commit_sha.slice(0, 12)}
              />
            </div>
          )}
          {selectedScope && <p>{selectedScope.scope}</p>}
        </section>
      );
    }
    if (selectedRepo.status === "UNAVAILABLE") {
      return (
        <section className="panel">
          <p className="notice danger" role="alert">
            仓库 {selectedRepo.repo_id} 当前不可用：{selectedRepo.detail}
          </p>
        </section>
      );
    }
    if (!selectedRepo.run_id) {
      const upstreams = waitingUpstreams(selectedRepo.repo_id, plan, repositories);
      return (
        <section className="panel form-stack">
          <div className="section-heading">
            <h2>{selectedRepo.repo_id} · 尚未启动运行</h2>
            <span className="badge">
              {upstreams.length > 0 ? `等待上游：${upstreams.join("、")}` : "已就绪可派发"}
            </span>
          </div>
          {upstreams.length > 0 ? (
            <p className="notice warning">
              该仓库依赖 <strong>{upstreams.join("、")}</strong> 产出有效受验提交后才会启动。你可以先切换到上游仓库查看或处理它的进度。
            </p>
          ) : (
            <div className="form-row-inline">
              <span className="muted">依赖已满足，可以启动该仓库的隔离运行。</span>
              <button
                type="button"
                className="primary"
                disabled={Boolean(pending)}
                onClick={() => void act("正在派发…", () => requirementsApi.dispatch(id))}
              >
                {pending === "正在派发…" ? pending : "开始执行"}
              </button>
            </div>
          )}
          {selectedCandidate && (
            <div className="inline-actions muted">
              <span>基准：{selectedCandidate.base_ref}</span>
              <CopyChip
                text={selectedCandidate.base_commit_sha}
                display={selectedCandidate.base_commit_sha.slice(0, 12)}
              />
            </div>
          )}
          {selectedScope && (
            <div>
              <h4>本仓范围</h4>
              <p>{selectedScope.scope}</p>
            </div>
          )}
          {selectedLocalAcs.length > 0 && (
            <div>
              <h4>分配给本仓的验收标准</h4>
              <ul style={{ margin: "6px 0 0", paddingLeft: 20 }}>
                {selectedLocalAcs.map((ac) => (
                  <li key={ac.id}>
                    <strong>{ac.id}</strong>：{ac.description}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </section>
      );
    }

    return (
      <EmbeddedRunStageView
        key={selectedRepo.run_id}
        runId={selectedRepo.run_id}
        stage={targetStage}
        railOpen={railOpen}
        repoLabel={selectedRepo.repo_id}
        acDescriptions={acDescriptions}
        initialArtifact={initialArtifact}
        onSelectStage={(next) => setSelectedStage(next)}
        onActionDone={() => void refresh()}
      />
    );
  };

  return (
    <div className="run-workspace">
      <header className="panel run-hero">
        <div className="run-hero-top">
          <div className="run-heading">
            <div className="run-eyebrow">
              <span>{requirement.project_id}</span>
              <span className="eyebrow-sep">·</span>
              <span>{modeDisplayLabel[entryMode]}</span>
              <span className="eyebrow-sep">·</span>
              <span>v{requirement.version}</span>
              <span className="eyebrow-sep">·</span>
              <span>{requirement.hitl_mode === "auto" ? "自动流转" : "人工审批"}</span>
              <span className="eyebrow-sep">·</span>
              <span>
                {writableRepos.length > 0
                  ? writableRepos.length <= 2
                    ? writableRepos.map((r) => r.repo_id).join(" · ")
                    : `${writableRepos.length} 个改动仓`
                  : `${requirement.candidates.length} 个候选仓`}
              </span>
            </div>
            <div className="run-title-row">
              <h1>{requirement.title}</h1>
              <span role="status" className={`badge ${badge.tone}`}>
                <span className="badge-dot" aria-hidden="true" />
                {badge.label}
              </span>
            </div>
            <div className="run-meta-chips">
              {requirement.builds && Object.keys(requirement.builds).length > 0 && (
                <details className="build-snapshot">
                  <summary>本次构建环境</summary>
                  {Object.entries(requirement.builds).map(([repo, build]) => (
                    <div key={repo} className="form-stack">
                      <strong>{repo} · {build.commit.slice(0,12)} · {build.manual ? "手动配置" : "仓库配置"}</strong>
                      {Object.entries(build.tools).map(([kind, id]) =>
                        <code key={kind} title={build.versions[kind]}>{kind}/{id} · {build.versions[kind].replace(/ sha256:[a-f0-9]+/g, "")}</code>)}
                      {!Object.keys(build.tools).length && <span>使用服务器默认工具，未固定版本</span>}
                      <span>构建 {build.project.build ? JSON.stringify(build.project.build) : "未配置"}</span>
                      <span>测试 {build.project.test ? JSON.stringify(build.project.test) : "未配置"}</span>
                    </div>
                  ))}
                </details>
              )}
              <CopyChip text={requirement.requirement_id} label={`复制需求 ID ${requirement.requirement_id}`} />
            </div>
          </div>

          <div className="run-actions">
            {!approved && !plan && (
              <button
                type="button"
                className="primary"
                disabled={Boolean(pending)}
                onClick={() => void act("正在分析…", () => requirementsApi.analyze(id), true)}
              >
                {pending === "正在分析…" ? pending : "分析资料与仓库"}
              </button>
            )}
            {!approved && plan && stage !== "stage1" && (
              <button
                type="button"
                className="primary"
                onClick={() => setSelectedStage("stage1")}
              >
                前往审批计划
              </button>
            )}
            {approved && hasPendingRepos && (
              <button
                type="button"
                className="primary"
                disabled={Boolean(pending)}
                onClick={() => void act("正在派发…", () => requirementsApi.dispatch(id))}
              >
                {pending === "正在派发…" ? pending : snapshot.status === "ready" ? "开始执行" : "派发可执行仓库"}
              </button>
            )}
            {approved && (
              <button
                type="button"
                className="secondary"
                disabled={Boolean(pending)}
                onClick={() => void act("正在新建修订…", () => requirementsApi.revise(id), true)}
              >
                {entryMode === "standard" ? "新建修订" : "基于最新提交重跑"}
              </button>
            )}
            {showRailToggle && (
              <button
                type="button"
                className="secondary desktop-rail-toggle"
                aria-pressed={railOpen}
                onClick={() => setRailPref(!railOpen)}
              >
                <IconPanelRight size={15} />
                <span>{railOpen ? "收起动态" : "展开动态"}</span>
              </button>
            )}
          </div>
        </div>

        <div className="run-telemetry">
          <div className="telemetry-items">
            <span className="telemetry-item">
              <span>资料</span>
              <strong>{requirement.sources.length} 份</strong>
            </span>
            {approved && (
              <span className="telemetry-item">
                <span>仓内验收</span>
                <strong>
                  {verifiedRepos}/{writableRepos.length} 仓通过
                </strong>
              </span>
            )}
            {cross?.required && (
              <span className="telemetry-item">
                <span>跨仓联调</span>
                <strong>
                  {cross.status === "passed"
                    ? "已通过"
                    : cross.status === "issue_open"
                      ? "待确认修复"
                      : cross.status === "fixing"
                        ? "修复中"
                        : cross.status === "stale"
                          ? "待复测"
                          : "待联调"}
                </strong>
              </span>
            )}
            <span className="telemetry-item">
              <span>创建于</span>
              <strong>{formatDateTime(requirement.created_at)}</strong>
            </span>
          </div>
          {stage !== currentStage && (
            <button type="button" className="text-button" onClick={() => setSelectedStage(null)}>
              回到当前阶段
            </button>
          )}
        </div>
      </header>
      <PublicationStatusBar id={id} revision={snapshot.status} />

      {(error || requirement.dispatch_error) && (
        <p className="notice danger" role="alert">
          {error || requirement.dispatch_error}
        </p>
      )}

      <StageNav
        items={navItems}
        selected={stage}
        onSelect={(next) => setSelectedStage(next)}
        ariaLabel="需求阶段"
      />

      {stage === "stage1" && (
        <>
          <div className="mobile-activity-bar">
            <span className="inline-actions" style={{ gap: 6 }}>
              <IconActivity size={14} className="muted" />
              <span className="muted">最近动态：</span>
              <strong>{currentReqActivity?.title ?? "等待分析事件"}</strong>
            </span>
            <a href="#run-activity">查看动态</a>
          </div>
          <div className={`run-columns ${railOpen ? "" : "rail-hidden"}`.trim()}>
            {entryMode === "standard" ? (
              <div className="form-stack">
              <ExternalReferencesCard key={id} record={requirement} onSaved={setSnapshot} />
              <PlanSpecSection
                key={requirement.requirement_id}
                record={requirement}
                approved={approved}
                plan={plan}
                prdMarkdown={snapshot.prd_markdown}
                tdMarkdown={tdDirty ? draftTd : (requirement.td_markdown ?? "")}
                tdDirty={tdDirty}
                dirty={dirty}
                pending={pending}
                onChangePlan={(next) => {
                  setDraftPlan(next);
                  setDirty(true);
                }}
                onChangeTd={(next) => {
                  setDraftTd(next);
                  setTdDirty(true);
                }}
                onAnalyze={(feedback, images) =>
                  act(
                    feedback || images?.length ? "正在修订 PRD…" : "正在分析…",
                    async () => {
                      if (dirty && plan) {
                        await requirementsApi.savePlan(id, plan);
                      }
                      return requirementsApi.analyze(id, feedback, images);
                    },
                    true,
                  )
                }
                onGenerateTd={(feedback, images) =>
                  act(
                    feedback || images?.length ? "正在修订 TD…" : "正在生成 TD…",
                    async () => {
                      if (dirty && plan) {
                        await requirementsApi.savePlan(id, plan);
                      }
                      if (tdDirty) {
                        await requirementsApi.saveTd(id, draftTd);
                      }
                      return requirementsApi.generateTd(id, feedback, images);
                    },
                    true,
                  )
                }
                onConfirmClarification={(cid, decision) => void act(
                  "正在确认决策…",
                  async () => {
                    if (dirty && plan) await requirementsApi.savePlan(id, plan);
                    return externalApi.confirm(id, cid, decision);
                  },
                  true,
                )}
                onSaveDraft={() => {
                  if (!plan) return;
                  void act("正在保存…", () => requirementsApi.savePlan(id, plan), true);
                }}
                onSaveTd={() => {
                  void act("正在保存 TD…", () => requirementsApi.saveTd(id, draftTd), true);
                }}
                onApprove={() => {
                  if (!plan) return;
                  void act(
                    "正在审批…",
                    async () => {
                      if (tdDirty) {
                        await requirementsApi.saveTd(id, draftTd);
                      }
                      return requirementsApi.approve(id, plan);
                    },
                    true,
                  );
                }}
              />
              </div>
            ) : (
              <section className="panel form-stack" aria-label="启动输入概览">
                <div className="section-heading">
                  <div className="inline-actions">
                    <h2>{modeDisplayLabel[entryMode]} · 输入概览</h2>
                    <span className="badge">已跳过规格审批</span>
                  </div>
                  <button
                    type="button"
                    className="primary compact"
                    onClick={() => setSelectedStage(entryMode === "verify" ? "stage3" : "stage2")}
                  >
                    前往{entryMode === "verify" ? "审查与验收" : "隔离实现"}
                  </button>
                </div>
                <p className="muted" style={{ margin: 0 }}>
                  {entryMode === "lite"
                    ? "快速交付模式已跳过需求级统一 PRD 审批，直接在各目标仓进入快速澄清、任务拆分与实现。"
                    : "独立验收模式已跳过规格设计与隔离实现，直接对照各仓基准提交执行审查、补测与验收。"}
                </p>
                <div className="spec-read-list">
                  {requirement.candidates.map((cand) => (
                    <div key={cand.repo_id} className="spec-read-row">
                      <div className="spec-read-main">
                        <div className="inline-actions" style={{ gap: 6 }}>
                          <strong>{cand.repo_id}</strong>
                          <span className={`badge ${cand.role === "write" ? "active" : ""}`}>
                            {cand.role === "reference"
                              ? "只读参考"
                              : entryMode === "verify"
                                ? "待验收"
                                : "改动仓库"}
                          </span>
                        </div>
                        <div className="inline-actions muted" style={{ gap: 8, marginTop: 4 }}>
                          {entryMode === "verify" && cand.target_commit_sha ? (
                            <>
                              <span>待验提交：{cand.target_ref ?? "HEAD"}</span>
                              <CopyChip
                                text={cand.target_commit_sha}
                                display={cand.target_commit_sha.slice(0, 12)}
                              />
                              <span>对照基准：{cand.base_ref}</span>
                              <CopyChip
                                text={cand.base_commit_sha}
                                display={cand.base_commit_sha.slice(0, 12)}
                              />
                            </>
                          ) : (
                            <>
                              <span>基准：{cand.base_ref}</span>
                              <CopyChip
                                text={cand.base_commit_sha}
                                display={cand.base_commit_sha.slice(0, 12)}
                              />
                            </>
                          )}
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
                {requirement.description && (
                  <details className="req-details" open>
                    <summary>需求 / 背景说明</summary>
                    <pre className="req-source">{requirement.description}</pre>
                  </details>
                )}
                {requirement.sources.some((s) => s.kind === "image") && (
                  <div className="image-thumb-grid">
                    {requirement.sources
                      .filter((s) => s.kind === "image")
                      .map((img) => {
                        const srcUrl = requirementsApi.sourceRawUrl(
                          requirement.requirement_id,
                          img.source_id,
                        );
                        return (
                          <a
                            key={img.source_id}
                            href={srcUrl}
                            target="_blank"
                            rel="noreferrer"
                            className="image-thumb-card"
                          >
                            <img src={srcUrl} alt={img.name} loading="lazy" />
                            <span className="image-thumb-caption">{img.name}</span>
                          </a>
                        );
                      })}
                  </div>
                )}
                {requirement.sources.length > 0 && (
                  <div className="inline-actions muted">
                    <span>已附带资料：</span>
                    {requirement.sources.map((src) => (
                      <span key={src.source_id} className="meta-tag">
                        {src.name}
                      </span>
                    ))}
                  </div>
                )}
              </section>
            )}
            {railOpen && (
              <RunActivity
                events={reqEvents.milestones}
                raw={reqEvents.raw}
                stream={reqEvents.stream}
                finished={snapshot.status === "accepted"}
                tasks={[]}
                onInspect={inspectReqEvent}
                onReconnect={reqEvents.reconnect}
              />
            )}
          </div>
        </>
      )}

      {stage === "stage2" && (
        entryMode === "verify" ? (
          <section className="panel form-stack">
            <div className="section-heading">
              <h2>独立验收模式已跳过隔离实现阶段</h2>
              <button type="button" className="primary compact" onClick={() => setSelectedStage("stage3")}>
                前往审查与验收
              </button>
            </div>
            <p className="muted" style={{ margin: 0 }}>
              本次交付直接对所选仓库的指定提交执行代码审查、补测与验收，不创建新功能实现任务。
            </p>
          </section>
        ) : (
          <>
            {approved && renderRepoSwitcher()}
            {renderSelectedRepoBody("stage2")}
          </>
        )
      )}

      {stage === "stage3" && (
        approved ? (
          <>
          {Boolean(requirement.external_drift?.length) && (
            <section className="panel form-stack">
              <h3>测试环境证据已过期</h3>
              {requirement.external_drift?.map((item) => (
                <p className="notice warning" key={item.resource_id}>
                  {item.resource_id} · 预期 {item.expected_version ?? "—"} · 实测 {item.observed_version ?? "待确认"}
                </p>
              ))}
            </section>
          )}
          <ProdTicketsPanel id={id} status={snapshot.status} />
          <AcceptanceStageView
            snapshot={snapshot}
            plan={plan}
            onUpdateSnapshot={(next) => setSnapshot(next)}
            onRefresh={() => void refresh()}
            onSelectRepo={(repoId) => setSelectedRepoId(repoId)}
            renderRepoSwitcher={renderRepoSwitcher}
            renderSelectedRepoBody={(initialArtifact) =>
              renderSelectedRepoBody("stage3", initialArtifact)
            }
          />
          </>
        ) : (
          renderSelectedRepoBody("stage3")
        )
      )}
    </div>
  );
}
