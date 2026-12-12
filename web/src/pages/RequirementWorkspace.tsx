import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import {
  requirementsApi,
  type Acceptance,
  type DeliveryPlan,
  type IntegrationPreset,
  type IntegrationProgress,
  type RepositoryProgress,
  type RequirementEntryMode,
  type RequirementLifecycleStatus,
  type RequirementStatus,
} from "../api/requirements";
import { CopyChip } from "../components/CopyChip";
import { Drawer } from "../components/Drawer";
import {
  IconActivity,
  IconCheckCircle,
  IconGitBranch,
  IconPanelRight,
  IconRefresh,
} from "../components/Icons";
import { PlanSpecSection } from "../requirements/PlanSpecSection";
import { RequirementReviewPanel, getRequirementReviewAvailability } from "../review/RequirementReviewPanel";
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

const checkMeta: Record<IntegrationProgress["status"], { label: string; tone: Tone }> = {
  pending: { label: "待联调", tone: "warning" },
  stale: { label: "待复验", tone: "warning" },
  passed: { label: "已通过", tone: "good" },
  failed: { label: "失败", tone: "danger" },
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

function IntegrationCard({
  ac,
  check,
  id,
  onUpdate,
}: {
  ac: Acceptance;
  check: IntegrationProgress;
  id: string;
  onUpdate: (snapshot: RequirementStatus) => void;
}) {
  const [evidenceOpen, setEvidenceOpen] = useState(false);
  const [observed, setObserved] = useState<Record<string, string>>({});
  const [result, setResult] = useState("");
  const [detail, setDetail] = useState("");
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const ready = Object.keys(check.expected_versions).length === ac.repo_ids.length;
  const meta = checkMeta[check.status];

  async function execute(action: () => Promise<RequirementStatus>): Promise<boolean> {
    setPending(true);
    setError("");
    try {
      onUpdate(await action());
      return true;
    } catch (cause) {
      setError((cause as Error).message);
      return false;
    } finally {
      setPending(false);
    }
  }

  const fillExpectedVersions = () => {
    setObserved({ ...check.expected_versions });
  };

  const openEvidenceDrawer = () => {
    setError("");
    setObserved((prev) =>
      Object.keys(prev).length > 0 ? prev : { ...check.expected_versions },
    );
    setEvidenceOpen(true);
  };

  return (
    <article className="req-check form-stack">
      <div className="req-row-head">
        <div className="inline-actions">
          <h3>
            {ac.id} · {ac.description}
          </h3>
          <span className="badge">{ac.required ? "必选" : "可选"}</span>
        </div>
        <span className={`badge ${meta.tone}`}>
          <span className="badge-dot" aria-hidden="true" />
          {meta.label}
        </span>
      </div>

      <dl className="req-versions">
        {ac.repo_ids.map((repo) => {
          const sha = check.expected_versions[repo];
          return (
            <div key={repo}>
              <dt>{repo}</dt>
              <dd>
                {sha ? (
                  <CopyChip text={sha} display={sha.slice(0, 12)} label={`复制 ${repo} 受验提交 ${sha}`} />
                ) : (
                  <span className="muted">等待仓内验收</span>
                )}
              </dd>
            </div>
          );
        })}
      </dl>

      {ready && (
        <div className="inline-actions">
          {ac.command && (
            <button
              type="button"
              className="primary compact"
              disabled={pending}
              onClick={() => void execute(() => requirementsApi.test(id, ac.id))}
            >
              {pending ? "正在执行联调…" : "运行联调命令"}
            </button>
          )}
          <button type="button" className="secondary compact" onClick={openEvidenceDrawer}>
            录入外部联调证据
          </button>
        </div>
      )}

      {ac.command && (
        <div className="integration-cmd-box">
          <span className="field-hint">已批准的联调命令</span>
          <pre className="req-source mono">{ac.command}</pre>
        </div>
      )}

      {check.evidence && (
        <details className="req-details" open={check.status === "failed"}>
          <summary>
            最近一次联调证据 · {check.evidence.origin === "automatic" ? "自动化执行" : "外部环境录入"} ·{" "}
            {formatDateTime(check.evidence.recorded_at)}
            {check.status === "stale" && "（提交组合已变更，需复验）"}
          </summary>
          <pre className="req-source">{check.evidence.details}</pre>
          <dl className="req-versions">
            {Object.entries(check.evidence.versions).map(([repo, sha]) => (
              <div key={repo}>
                <dt>{repo}</dt>
                <dd>
                  <CopyChip text={sha} display={sha.slice(0, 12)} />
                </dd>
              </div>
            ))}
          </dl>
        </details>
      )}

      {error && !evidenceOpen && (
        <p className="notice danger" role="alert">
          {error}
        </p>
      )}

      <Drawer
        open={evidenceOpen}
        size="md"
        title={`录入外部联调证据 · ${ac.id}`}
        subtitle={ac.description}
        footer={
          <>
            <button type="button" className="secondary compact" onClick={fillExpectedVersions}>
              填入当前受验提交
            </button>
            <div className="inline-actions">
              <button type="button" className="secondary" onClick={() => setEvidenceOpen(false)}>
                取消
              </button>
              <button type="submit" form={`evidence-form-${ac.id}`} className="primary" disabled={pending}>
                {pending ? "正在保存…" : "保存联调证据"}
              </button>
            </div>
          </>
        }
        onClose={() => setEvidenceOpen(false)}
      >
        {error && (
          <p className="notice danger" role="alert">
            {error}
          </p>
        )}
        <form
          id={`evidence-form-${ac.id}`}
          className="form-stack"
          onSubmit={async (event: FormEvent) => {
            event.preventDefault();
            const versions = Object.fromEntries(
              ac.repo_ids.map((repo) => [repo, (observed[repo] ?? "").trim()]),
            );
            const ok = await execute(() =>
              requirementsApi.evidence(id, {
                ac_id: ac.id,
                versions,
                passed: result === "pass",
                details: detail,
              }),
            );
            if (ok) {
              setEvidenceOpen(false);
            }
          }}
        >
          <p className="field-hint">请确认外部联调环境实际运行的各仓库提交 SHA，与当前受验提交一致才能生效。</p>
          {ac.repo_ids.map((repo) => (
            <label key={repo} className="field-label">
              <span>{repo} 的实际运行提交</span>
              <input
                required
                className="mono"
                value={observed[repo] ?? ""}
                onChange={(event) => setObserved({ ...observed, [repo]: event.target.value })}
              />
            </label>
          ))}
          <label className="field-label">
            <span>实测结果</span>
            <select required value={result} onChange={(event) => setResult(event.target.value)}>
              <option value="">选择实测结果</option>
              <option value="pass">通过</option>
              <option value="fail">失败</option>
            </select>
          </label>
          <label className="field-label">
            <span>测试记录或证据链接</span>
            <textarea
              required
              rows={5}
              value={detail}
              onChange={(event) => setDetail(event.target.value)}
              placeholder="填写实测步骤、接口返回摘要、日志或测试环境截图链接…"
            />
          </label>
        </form>
      </Drawer>
    </article>
  );
}

export function RequirementWorkspace({
  id,
  openRequirement,
}: {
  id: string;
  openRequirement: (id: string) => void;
}) {
  const [snapshot, setSnapshot] = useState<RequirementStatus | null>(null);
  const [integrationPresets, setIntegrationPresets] = useState<IntegrationPreset[]>([]);
  const [draftPlan, setDraftPlan] = useState<DeliveryPlan | null>(null);
  const [dirty, setDirty] = useState(false);
  const [selectedStage, setSelectedStage] = useState<Stage | null>(null);
  const [selectedRepoId, setSelectedRepoId] = useState<string | null>(null);
  const [railOpen, setRailOpen] = useState(true);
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
      } catch (cause) {
        if (!signal?.aborted) setError((cause as Error).message);
      }
    },
    [id, dirty],
  );

  useEffect(() => {
    const abort = new AbortController();
    void refresh(abort.signal);
    return () => abort.abort();
  }, [id, refresh]);

  const projectId = snapshot?.requirement.project_id;
  useEffect(() => {
    if (!projectId) return;
    const abort = new AbortController();
    requirementsApi
      .projects(abort.signal)
      .then((res) => {
        if (abort.signal.aborted) return;
        const proj = res.projects.find((p) => p.project_id === projectId);
        setIntegrationPresets(proj?.integration_presets ?? []);
      })
      .catch(() => {
        if (!abort.signal.aborted) setIntegrationPresets([]);
      });
    return () => abort.abort();
  }, [projectId]);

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

  const requiredIntegration = integration.filter((check) =>
    plan?.acceptance.some((ac) => ac.id === check.ac_id && ac.required),
  );
  const passedIntegration = requiredIntegration.filter((c) => c.status === "passed").length;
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
      integration.some((c) => c.status === "failed") ||
      writableRepos.some((r) => r.current_stage === "stage3" && ["ESCALATED", "FAILED"].includes(r.status))
    ) {
      return { tone: "danger", label: "验收受阻" };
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
        requiredIntegration.length > 0
          ? `${verifiedRepos}/${writableRepos.length} 仓 · ${passedIntegration}/${requiredIntegration.length} 联调`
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

  const renderSelectedRepoBody = (targetStage: "stage2" | "stage3") => {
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
                onClick={() => setRailOpen((open) => !open)}
              >
                <IconPanelRight size={15} />
                <span>{railOpen ? "收起动态" : "展开动态"}</span>
              </button>
            )}
          </div>
        </div>

        {approved && getRequirementReviewAvailability(snapshot).canStart && (
          <div className="notice info review-banner" role="status">
            <span>所有仓库运行已停止，可以对本次需求发起复盘评测。</span>
            <button
              type="button"
              className="secondary compact"
              onClick={() => {
                setSelectedStage("stage3");
                window.setTimeout(() => {
                  document.getElementById("requirement-review")?.scrollIntoView({ behavior: "smooth" });
                }, 60);
              }}
            >
              评测本次需求
            </button>
          </div>
        )}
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
            {requiredIntegration.length > 0 && (
              <span className="telemetry-item">
                <span>跨仓联调</span>
                <strong>
                  {passedIntegration}/{requiredIntegration.length} 通过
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
              <PlanSpecSection
                key={requirement.requirement_id}
                record={requirement}
                approved={approved}
                plan={plan}
                prdMarkdown={snapshot.prd_markdown}
                integrationPresets={integrationPresets}
                dirty={dirty}
                pending={pending}
                onChangePlan={(next) => {
                  setDraftPlan(next);
                  setDirty(true);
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
                onSaveDraft={() => {
                  if (!plan) return;
                  void act("正在保存…", () => requirementsApi.savePlan(id, plan), true);
                }}
                onApprove={() => {
                  if (!plan) return;
                  void act("正在审批…", () => requirementsApi.approve(id, plan), true);
                }}
              />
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
        <>
          {approved && plan && integration.length > 0 && (
            <section className="panel integration-panel form-stack" aria-label="跨仓联调验收">
              <div className="section-heading">
                <div className="inline-actions">
                  <h2>跨仓联调与提交组合验收</h2>
                  <span
                    className={`badge ${
                      snapshot.status === "accepted"
                        ? "good"
                        : integration.some((c) => c.status === "failed")
                          ? "danger"
                          : "warning"
                    }`}
                  >
                    {snapshot.status === "accepted" ? (
                      <IconCheckCircle size={13} />
                    ) : (
                      <span className="badge-dot" aria-hidden="true" />
                    )}
                    <span>
                      {passedIntegration}/{requiredIntegration.length} 必选通过
                    </span>
                  </span>
                </div>
                <button
                  type="button"
                  className="ghost compact"
                  onClick={() => void refresh()}
                  title="刷新验收状态"
                >
                  <IconRefresh size={13} />
                  <span>刷新</span>
                </button>
              </div>
              {integration.map((check) => {
                const ac = plan.acceptance.find((item) => item.id === check.ac_id);
                if (!ac) return null;
                return (
                  <IntegrationCard
                    key={check.ac_id}
                    id={id}
                    check={check}
                    ac={ac}
                    onUpdate={(next) => setSnapshot(next)}
                  />
                );
              })}
            </section>
          )}
          {approved && (
            <div id="requirement-review">
              <RequirementReviewPanel
                snapshot={snapshot}
                onSelectRepo={(repoId) => setSelectedRepoId(repoId)}
              />
            </div>
          )}
          {approved && renderRepoSwitcher()}
          {renderSelectedRepoBody("stage3")}
        </>
      )}
    </div>
  );
}
