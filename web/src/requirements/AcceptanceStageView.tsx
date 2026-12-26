import { useCallback, useEffect, useMemo, useState } from "react";
import {
  requirementsApi,
  type Acceptance,
  type DeliveryPlan,
  type RepoAcceptanceOverview,
  type RequirementAcceptanceOverview,
  type RequirementStatus,
} from "../api/requirements";
import { CopyChip } from "../components/CopyChip";
import { Drawer } from "../components/Drawer";
import {
  IconCheck,
  IconCheckCircle,
  IconCode,
  IconCopy,
  IconFileText,
  IconGitBranch,
  IconListChecks,
  IconRefresh,
} from "../components/Icons";
import { RequirementReviewPanel, getRequirementReviewAvailability } from "../review/RequirementReviewPanel";
import { formatDateTime, statusInfo, Tone } from "../run/model";
import { CrossRepoIntegrationPanel } from "./CrossRepoIntegrationPanel";
import { E2eAcceptancePanel } from "./E2eAcceptancePanel";

type AcceptanceSubTab = "overview" | "details";

const verdictMeta: Record<
  "Verified" | "Failed" | "Unverifiable" | "Pending",
  { label: string; tone: Tone }
> = {
  Verified: { label: "已通过", tone: "good" },
  Failed: { label: "未通过", tone: "danger" },
  Unverifiable: { label: "缺少证据", tone: "warning" },
  Pending: { label: "待核验", tone: "neutral" },
};

function buildDeliveryReportMarkdown(
  snapshot: RequirementStatus,
  overview: RequirementAcceptanceOverview | null,
): string {
  const { requirement } = snapshot;
  const cross = snapshot.cross_repo_integration;
  const plan = requirement.plan;
  const lines: string[] = [
    `# 需求验收交付报告：${requirement.title}`,
    "",
    `- **需求 ID**：\`${requirement.requirement_id}\``,
    `- **项目**：${requirement.project_id}（v${requirement.version}）`,
    `- **验收状态**：${snapshot.status}`,
    `- **导出时间**：${new Date().toLocaleString("zh-CN", { hour12: false })}`,
    "",
  ];
  if (plan?.goal) {
    lines.push("## 交付目标", "", plan.goal, "");
  }
  if (overview?.repositories.length) {
    lines.push(
      "## 各仓库验收汇总",
      "",
      "| 仓库 | 状态 | 集成分支 | 受验提交 | 变更文件 | 测试通过 | 审查未解决 |",
      "| --- | --- | --- | --- | --- | --- | --- |",
    );
    for (const r of overview.repositories) {
      if (r.role === "reference") continue;
      const testStr = r.test_summary
        ? `${r.test_summary.passed}/${r.test_summary.total} (${r.test_summary.pass_rate}%)`
        : "—";
      const fndStr = r.findings_summary ? `${r.findings_summary.open}/${r.findings_summary.total}` : "—";
      lines.push(
        `| ${r.repo_id} | ${statusInfo(r.status).label} | \`${r.branch ?? "—"}\` | \`${r.verified_commit_sha?.slice(0, 12) ?? "—"}\` | ${r.changed_files_count} | ${testStr} | ${fndStr} |`,
      );
    }
    lines.push("");
  }
  if (cross?.required) {
    lines.push(
      "## 跨仓联调验收",
      "",
      `- **状态**：${cross.status === "passed" ? "已通过" : cross.status}`,
      ...(cross.approval ? [`- **确认时间**：${cross.approval.approved_at}`] : []),
      "",
    );
  }
  if (plan?.acceptance.length) {
    lines.push("## 仓内验收标准核验清单", "");
    for (const ac of plan.acceptance) {
      if (ac.scope === "integration") continue;
      const repoVerdicts = (overview?.repositories ?? []).flatMap((r) =>
        r.verdicts
          .filter((v) => v.ac_id === ac.id)
          .map((v) => `${r.repo_id}: ${verdictMeta[v.status].label}${v.rationale ? `（${v.rationale}）` : ""}`),
      );
      lines.push(
        `- **${ac.id}** [仓内验收 · ${ac.repo_ids.join(", ")}]：${ac.description}`,
      );
      if (repoVerdicts.length) {
        lines.push(`  - 核验结果：${repoVerdicts.join("；")}`);
      }
    }
    lines.push("");
  }
  return lines.join("\n");
}

function CommandCopyBox({ label, command }: { label: string; command: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(command);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // ignore
    }
  };
  return (
    <div className="delivery-cmd-row">
      <span className="field-hint">{label}</span>
      <div className="delivery-cmd-box">
        <pre className="delivery-cmd-code mono">{command}</pre>
        <button type="button" className="secondary compact" onClick={() => void copy()}>
          {copied ? <IconCheck size={13} /> : <IconCopy size={13} />}
          <span>{copied ? "已复制" : "复制"}</span>
        </button>
      </div>
    </div>
  );
}

function RepoDeliveryCard({
  requirementId,
  requirementTitle,
  managed,
  remote,
  pendingDelivery,
  repo,
  localAcs,
  onOpenDetail,
  onDelivered,
}: {
  requirementId: string;
  requirementTitle: string;
  managed: boolean;
  remote?: string;
  pendingDelivery?: boolean;
  repo: RepoAcceptanceOverview;
  localAcs: Acceptance[];
  onOpenDetail: (repoId: string, artifact?: string) => void;
  onDelivered: (next: RequirementStatus) => void;
}) {
  const [strategy, setStrategy] = useState<"merge" | "squash">("merge");
  const [busy, setBusy] = useState<"" | "merge" | "pr">("");
  const [error, setError] = useState("");

  const isDone = repo.status === "COMPLETED" && repo.report_valid === true;
  const githubSupported = !managed || /^(?:https:\/\/github\.com\/|ssh:\/\/git@github\.com\/)[\w.-]+\/[\w.-]+$/i.test(remote || "");
  const isAttention = ["PAUSED_HITL", "ESCALATED", "FAILED", "STALE", "UNAVAILABLE"].includes(
    repo.status,
  );
  const stateTone: Tone = isDone
    ? "good"
    : repo.status === "FAILED" || repo.status === "ESCALATED" || repo.status === "UNAVAILABLE"
      ? "danger"
      : repo.status === "PAUSED_HITL" || repo.status === "STALE"
        ? "warning"
        : "active";
  const stateLabel = isDone
    ? "已验收可交付"
    : repo.status === "PAUSED_HITL"
      ? "等待人工审批"
      : statusInfo(repo.status).label;
  const baseRef = repo.base_ref && repo.base_ref !== "HEAD" ? repo.base_ref : "main";
  const branch = repo.branch || "";
  const delivery = repo.delivery ?? null;
  const mergeCmd = branch
    ? strategy === "squash"
      ? `git checkout ${baseRef} && git merge --squash ${branch} && git commit -m "feat(${repo.repo_id}): ${requirementTitle.replace(/"/g, '\\"')}"`
      : `git checkout ${baseRef} && git merge --no-ff ${branch}`
    : "";
  const prCmd = branch
    ? `git push -u origin ${branch} && gh pr create --base ${baseRef} --head ${branch} --title "${requirementTitle.replace(/"/g, '\\"')}"`
    : "";

  const handleMerge = async () => {
    setBusy("merge");
    setError("");
    try {
      const next = await requirementsApi.mergeRepo(requirementId, repo.repo_id, strategy, baseRef);
      onDelivered(next);
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusy("");
    }
  };

  const handleCreatePr = async () => {
    setBusy("pr");
    setError("");
    try {
      const next = await requirementsApi.createRepoPr(requirementId, repo.repo_id, {
        title: requirementTitle,
        base_branch: baseRef,
      });
      onDelivered(next);
    } catch (cause) {
      setError((cause as Error).message);
      void requirementsApi.status(requirementId).then(onDelivered).catch(() => {});
    } finally {
      setBusy("");
    }
  };

  return (
    <article className={`repo-acc-card tone-${stateTone} form-stack`}>
      <div className="req-row-head">
        <div className="inline-actions" style={{ gap: 8 }}>
          <IconGitBranch size={15} />
          <strong>{repo.repo_id}</strong>
          <span className={`badge ${stateTone}`}>
            <span className="badge-dot" aria-hidden="true" />
            {stateLabel}
          </span>
          {delivery && (
            delivery.mode === "pr" && delivery.pr_url ? (
              <a
                href={delivery.pr_url}
                target="_blank"
                rel="noreferrer"
                className="badge good"
                style={{ textDecoration: "none" }}
              >
                <IconCheckCircle size={12} />
                <span>PR #{delivery.pr_number ?? "已创建"}</span>
              </a>
            ) : (
              <span className="badge good">
                <IconCheckCircle size={12} />
                <span>已合入 {delivery.target_branch}</span>
              </span>
            )
          )}
          {repo.changed_files_count > 0 && (
            <span className="badge">{repo.changed_files_count} 个变更文件</span>
          )}
          {repo.test_summary && repo.test_summary.total > 0 && (
            <span className={`badge ${repo.test_summary.failed > 0 ? "danger" : "good"}`}>
              测试 {repo.test_summary.passed}/{repo.test_summary.total}
            </span>
          )}
          {repo.findings_summary && (
            <button
              type="button"
              className={`badge ${repo.findings_summary.blocking_open > 0 ? "danger" : "good"}`}
              style={{ cursor: "pointer", border: "none" }}
              onClick={() => onOpenDetail(repo.repo_id, "$findings")}
              title="点击查看代码审查详情"
            >
              CR {repo.findings_summary.open === 0 ? "0 阻断" : `${repo.findings_summary.open} 项未关闭`}
            </button>
          )}
        </div>
        <div className="inline-actions" style={{ gap: 6 }}>
          {isAttention ? (
            <button
              type="button"
              className="primary compact"
              onClick={() => onOpenDetail(repo.repo_id, "$acceptance")}
            >
              {repo.status === "PAUSED_HITL" ? "前往审批" : "前往处理"}
            </button>
          ) : (
            <button
              type="button"
              className="secondary compact"
              onClick={() => onOpenDetail(repo.repo_id, "$diff")}
            >
              查看代码变更
            </button>
          )}
          <button
            type="button"
            className="ghost compact"
            onClick={() => onOpenDetail(repo.repo_id, "$tests")}
          >
            查看测试
          </button>
        </div>
      </div>

      {repo.acceptance_passed === false && repo.result_line && (
        <p className="notice danger" role="alert">{repo.result_line}</p>
      )}
      {/* Compact Repo Acceptance Items */}
      {localAcs.length > 0 && (
        <div className="repo-acc-verdict-list">
          {localAcs.map((ac) => {
            const v = repo.verdicts.find((item) => item.ac_id === ac.id);
            const st = v ? v.status : "Pending";
            const vMeta = verdictMeta[st];
            const evidenceCases = v?.evidence_case_ids ?? [];
            return (
              <div key={ac.id} className="repo-acc-verdict-item">
                <div className="ac-verdict-head">
                  <div className="inline-actions" style={{ gap: 6 }}>
                    <code className="file-chip">{ac.id}</code>
                    <span className="badge">{ac.required ? "必选" : "可选"}</span>
                  </div>
                  <span className={`badge ${vMeta.tone}`}>
                    <span className="badge-dot" aria-hidden="true" />
                    {vMeta.label}
                  </span>
                </div>
                <p style={{ margin: "6px 0 0", fontSize: 13.5, fontWeight: 520, lineHeight: 1.5 }}>
                  {ac.description}
                </p>
                {v?.rationale && (
                  <p className="muted" style={{ margin: "4px 0 0", fontSize: 12.5, lineHeight: 1.5 }}>
                    {v.rationale}
                  </p>
                )}
                {evidenceCases.length > 0 && (
                  <div className="ac-evidence-chips">
                    {evidenceCases.map((caseId) => (
                      <button
                        key={caseId}
                        type="button"
                        className="ac-evidence-chip mono"
                        onClick={() => onOpenDetail(repo.repo_id, "$tests")}
                        title="点击查看对应测试证据"
                      >
                        <IconCheck size={11} />
                        <span>{caseId}</span>
                      </button>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* Delivery Action Bar & Left-Aligned Manual Commands */}
      {branch && (
        <div className="form-stack" style={{ gap: 8 }}>
          {delivery && (
            <div className="delivery-status-banner">
              <div className="inline-actions" style={{ gap: 8 }}>
                <IconCheckCircle size={15} />
                {delivery.mode === "pr" ? (
                  <span>
                    已创建 PR {delivery.pr_number ? `#${delivery.pr_number}` : ""}（目标分支{" "}
                    <code className="mono">{delivery.target_branch}</code>）
                  </span>
                ) : (
                  <span>
                    已通过 <strong>{delivery.mode === "squash" ? "Squash" : "Merge"}</strong> 合入{" "}
                    <code className="mono">{delivery.target_branch}</code>
                    {delivery.commit_sha ? ` (${delivery.commit_sha.slice(0, 8)})` : ""}
                  </span>
                )}
                <span className="muted" style={{ fontSize: 12 }}>
                  {delivery.mode === "pr" && (delivery.provider || delivery.head_commit_sha) && <span> {delivery.provider || "PR"} · {delivery.state || "已确认"}{delivery.draft ? " · 草稿" : ""}{delivery.head_commit_sha ? ` · Head ${delivery.head_commit_sha.slice(0, 12)}` : ""} · </span>}
                  {formatDateTime(delivery.delivered_at)}
                </span>
              </div>
              {delivery.pr_url && (
                <a
                  href={delivery.pr_url}
                  target="_blank"
                  rel="noreferrer"
                  className="secondary compact"
                  style={{ textDecoration: "none" }}
                >
                  打开 PR ↗
                </a>
              )}
            </div>
          )}

          {pendingDelivery && <p className="notice warning">远端交付待对账；请重试查询实际 PR 回执，未确认前不算交付成功。</p>}
          {managed && <p className="muted">{githubSupported ? "GitHub · 支持创建 PR，托管仓不执行本地合入" : "当前远端仅支持 Git 同步；请由仓库管理员按已验收提交在平台完成交付。"}</p>}
          {isDone && (
            <div className="delivery-action-bar">
              <div className="inline-actions" style={{ gap: 8 }}>
                <span className="muted" style={{ fontSize: 12.5 }}>
                  交付分支
                </span>
                <CopyChip
                  text={branch}
                  display={repo.verified_commit_sha ? `${branch} (${repo.verified_commit_sha.slice(0, 8)})` : branch}
                  label={`复制交付分支名 ${branch}`}
                />
              </div>
              <div className="inline-actions" style={{ gap: 6 }}>
                {!managed && <>
                <select
                  className="delivery-strategy-select"
                  aria-label="合入方式"
                  value={strategy}
                  disabled={Boolean(busy)}
                  onChange={(e) => setStrategy(e.target.value as "merge" | "squash")}
                >
                  <option value="merge">Merge 合入</option>
                  <option value="squash">Squash 合入</option>
                </select>
                <button
                  type="button"
                  className="primary compact"
                  disabled={Boolean(busy)}
                  onClick={() => void handleMerge()}
                >
                  {busy === "merge" ? "合入中…" : `一键合入 ${baseRef}`}
                </button>
                </>}
                <button
                  type="button"
                  className="secondary compact"
                  disabled={Boolean(busy) || !githubSupported}
                  onClick={() => void handleCreatePr()}
                >
                  {busy === "pr" ? "确认远端 PR 中…" : pendingDelivery ? "重试对账" : "一键创建 PR"}
                </button>
              </div>
            </div>
          )}

          {error && (
            <p className="notice danger" role="alert" style={{ margin: 0 }}>
              {error}
            </p>
          )}

          {!managed && <details className="req-details">
            <summary>
              手动合入与 PR 命令 · <code className="mono">{branch}</code>
            </summary>
            <div className="delivery-cmds">
              <CommandCopyBox label="本地合入命令" command={mergeCmd} />
              <CommandCopyBox label="推送并创建 PR 命令" command={prCmd} />
            </div>
          </details>}
        </div>
      )}
    </article>
  );
}

export function AcceptanceStageView({
  snapshot,
  plan,
  onUpdateSnapshot,
  onRefresh,
  onSelectRepo,
  renderRepoSwitcher,
  renderSelectedRepoBody,
}: {
  snapshot: RequirementStatus;
  plan: DeliveryPlan | null;
  onUpdateSnapshot: (next: RequirementStatus) => void;
  onRefresh: () => void;
  onSelectRepo: (repoId: string) => void;
  renderRepoSwitcher: () => React.ReactNode;
  renderSelectedRepoBody: (initialArtifact?: string) => React.ReactNode;
}) {
  const id = snapshot.requirement.requirement_id;
  const [subTab, setSubTab] = useState<AcceptanceSubTab>("overview");
  const [detailArtifact, setDetailArtifact] = useState<string>("$diff");
  const [retroOpen, setRetroOpen] = useState(false);
  const [overview, setOverview] = useState<RequirementAcceptanceOverview | null>(null);
  const [copiedReport, setCopiedReport] = useState(false);

  const loadOverview = useCallback(
    async (signal?: AbortSignal) => {
      try {
        const data = await requirementsApi.acceptanceOverview(id, signal);
        if (!signal?.aborted) setOverview(data);
      } catch {
        // Non-fatal: fallback gracefully to snapshot data
      }
    },
    [id],
  );

  useEffect(() => {
    const abort = new AbortController();
    void loadOverview(abort.signal);
    return () => abort.abort();
  }, [loadOverview, snapshot.status, snapshot.repositories, snapshot.cross_repo_integration]);

  const summary = overview?.summary;
  const reviewAvail = getRequirementReviewAvailability(snapshot);
  const cross = snapshot.cross_repo_integration;

  const writableOverviewRepos: RepoAcceptanceOverview[] = useMemo(() => {
    if (overview?.repositories.length) {
      return overview.repositories.filter((r) => r.role !== "reference");
    }
    return snapshot.repositories
      .filter((r) => r.status !== "reference")
      .map((r) => ({
        repo_id: r.repo_id,
        role: "write" as const,
        scope: plan?.repositories.find((p) => p.repo_id === r.repo_id)?.scope ?? "",
        run_id: r.run_id,
        status: r.status,
        branch: r.branch,
        base_ref: snapshot.requirement.candidates.find((c) => c.repo_id === r.repo_id)?.base_ref ?? null,
        base_commit_sha:
          snapshot.requirement.candidates.find((c) => c.repo_id === r.repo_id)?.base_commit_sha ?? null,
        submitted_commit_sha: null,
        verified_commit_sha: r.verified_commit_sha,
        report_valid: null,
        report_validity_detail: null,
        pause_kind: r.pause_kind,
        changed_files_count: 0,
        acceptance_passed: null,
        result_line: "",
        check_scope_line: "",
        blocking_reasons: [],
        verdicts: [],
        fix_trail_count: 0,
        test_summary: null,
        findings_summary: null,
        delivery: snapshot.requirement.deliveries?.[r.repo_id] ?? null,
      }));
  }, [overview, snapshot, plan]);

  const headline = (() => {
    if (snapshot.status === "accepted") {
      return {
        tone: "good" as Tone,
        title: "全部必选仓内验收与跨仓联调均已通过，可合入交付",
      };
    }
    if (snapshot.status === "blocked") {
      return {
        tone: "danger" as Tone,
        title:
          cross?.status === "issue_open"
            ? "跨仓联调已生成根因诊断，请确认修复方案并派发，或忽略后直接通过"
            : "存在验收未通过或阻断项，请优先处理下方标红仓库",
      };
    }
    if (snapshot.status === "waiting") {
      return {
        tone: "warning" as Tone,
        title: "有仓库等待你最终审批，请点击对应仓库前往确认批准或打回",
      };
    }
    if (snapshot.status === "integration" || snapshot.status === "retest") {
      return {
        tone: "warning" as Tone,
        title:
          snapshot.status === "retest"
            ? "相关仓库已产出新版本，请复测跨仓联调后点击「联调通过」或继续反馈问题"
            : "仓内验收已全部通过，请在本地或 E2E 环境联调后点击「联调通过」或「反馈联调问题」",
      };
    }
    return {
      tone: "active" as Tone,
      title: "审查与验收进行中，可随时展开查看各仓代码与测试进展",
    };
  })();

  const copyDeliveryMarkdown = async () => {
    const md = buildDeliveryReportMarkdown(snapshot, overview);
    try {
      await navigator.clipboard.writeText(md);
      setCopiedReport(true);
      window.setTimeout(() => setCopiedReport(false), 1800);
    } catch {
      // ignore
    }
  };

  const downloadDeliveryMarkdown = () => {
    const md = buildDeliveryReportMarkdown(snapshot, overview);
    const blob = new Blob([md], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${snapshot.requirement.requirement_id}-acceptance-report.md`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const openRepoDetail = (repoId: string, artifact = "$diff") => {
    onSelectRepo(repoId);
    setDetailArtifact(artifact);
    setSubTab("details");
  };

  return (
    <div className="acceptance-stage form-stack">
      {/* Top Executive Acceptance Summary */}
      <section className={`panel acc-summary-panel tone-${headline.tone}`} aria-label="验收结论总览">
        <div className="acc-summary-top">
          <div className="acc-summary-headline">
            <span className={`badge ${headline.tone}`}>
              {headline.tone === "good" ? (
                <IconCheckCircle size={13} />
              ) : (
                <span className="badge-dot" aria-hidden="true" />
              )}
              <span>验收结论</span>
            </span>
            <h2>{headline.title}</h2>
          </div>
          <div className="inline-actions">
            <button type="button" className="secondary compact" onClick={() => void copyDeliveryMarkdown()}>
              {copiedReport ? <IconCheck size={13} /> : <IconCopy size={13} />}
              <span>{copiedReport ? "已复制验收报告" : "复制验收报告"}</span>
            </button>
            <button type="button" className="ghost compact" onClick={downloadDeliveryMarkdown}>
              <IconFileText size={13} />
              <span>导出报告</span>
            </button>
            <button
              type="button"
              className="ghost compact"
              onClick={() => setRetroOpen(true)}
              title="用于分析 AI 执行耗时与流程配置调优（非业务验收必看）"
            >
              <span>AI 复盘</span>
              {reviewAvail.canStart && <span className="tab-dot" aria-hidden="true" />}
            </button>
            <button
              type="button"
              className="ghost compact"
              onClick={() => {
                onRefresh();
                void loadOverview();
              }}
              title="刷新验收状态"
            >
              <IconRefresh size={13} />
              <span>刷新</span>
            </button>
          </div>
        </div>

        <div className="acc-kpi-row">
          <div className="acc-kpi-tile">
            <span className="muted">仓内验收</span>
            <strong>
              {summary
                ? `${summary.repo_verified}/${summary.repo_total} 仓`
                : `${snapshot.repositories.filter((r) => r.status === "COMPLETED").length}/${snapshot.repositories.filter((r) => r.status !== "reference").length} 仓`}
            </strong>
            {summary && summary.repo_ac_total > 0 && (
              <small className="muted">
                仓内验收项 {summary.repo_ac_verified}/{summary.repo_ac_total} 通过
              </small>
            )}
          </div>
          <div className="acc-kpi-tile">
            <span className="muted">跨仓联调</span>
            <strong>
              {cross?.required
                ? cross.status === "passed"
                  ? "已通过"
                  : cross.status === "issue_open"
                    ? "待确认修复"
                    : cross.status === "fixing"
                      ? "修复中"
                      : cross.status === "stale"
                        ? "待复测"
                        : cross.ready
                          ? "待联调"
                          : "等待各仓"
                : "无需跨仓联调"}
            </strong>
            <small className="muted">
              {cross?.required
                ? cross.feedbacks.length > 0
                  ? `累计 ${cross.feedbacks.length} 条联调反馈`
                  : `${Object.keys(cross.expected_versions).length}/${plan?.repositories.length ?? 0} 仓就绪`
                : "单仓交付"}
            </small>
          </div>
          <div className="acc-kpi-tile">
            <span className="muted">代码审查</span>
            <strong>
              {summary
                ? summary.findings_open === 0
                  ? "全部收敛"
                  : `${summary.findings_open} 项未关闭`
                : "—"}
            </strong>
            <small className="muted">
              {summary ? `累计发现 ${summary.findings_total} 项` : "等待审查报告"}
            </small>
          </div>
          <div className="acc-kpi-tile">
            <span className="muted">自动化测试</span>
            <strong>
              {summary && summary.test_total > 0
                ? `${summary.test_passed}/${summary.test_total} 通过`
                : "—"}
            </strong>
            <small className="muted">
              {summary && summary.test_total > 0
                ? summary.test_failed > 0
                  ? `${summary.test_failed} 个用例失败`
                  : "全部通过"
                : "等待测试证据"}
            </small>
          </div>
        </div>

        {/* Clean 2-Tab Sub-Navigation (Zero Duplication) */}
        <div className="acc-subnav" role="tablist" aria-label="验收视图切换">
          <button
            type="button"
            role="tab"
            className="workspace-tab"
            aria-selected={subTab === "overview"}
            onClick={() => setSubTab("overview")}
          >
            <IconListChecks size={14} />
            <span>验收与交付</span>
          </button>
          <button
            type="button"
            role="tab"
            className="workspace-tab"
            aria-selected={subTab === "details"}
            onClick={() => setSubTab("details")}
          >
            <IconCode size={14} />
            <span>代码与测试明细</span>
            <span className="tab-count">{writableOverviewRepos.length}</span>
          </button>
        </div>
      </section>

      {/* Tab 1: Unified Acceptance & Delivery (Cross-Repo Integration + Per-Repo Acceptance & Merge Cards) */}
      {subTab === "overview" && (
        <div className="form-stack">
          <CrossRepoIntegrationPanel snapshot={snapshot} onUpdate={onUpdateSnapshot} />
          <E2eAcceptancePanel snapshot={snapshot} onUpdate={onUpdateSnapshot} />

          <section className="panel form-stack" aria-label="各仓库验收与交付">
            <div className="section-heading">
              <h3>各仓库验收与交付（{writableOverviewRepos.length} 仓）</h3>
            </div>

            <div className="repo-acc-grid">
              {writableOverviewRepos.map((repo) => {
                const localAcs = (plan?.acceptance ?? []).filter(
                  (ac) => ac.scope === "repository" && ac.repo_ids.includes(repo.repo_id),
                );
                return (
                  <RepoDeliveryCard
                    managed={snapshot.requirement.candidates.find(c => c.repo_id === repo.repo_id)?.source_mode === "managed"}
                    remote={snapshot.requirement.candidates.find(c => c.repo_id === repo.repo_id)?.remote}
                    pendingDelivery={Boolean(snapshot.requirement.pending_deliveries?.[repo.repo_id])}
                    key={repo.repo_id}
                    requirementId={id}
                    requirementTitle={snapshot.requirement.title}
                    repo={{
                      ...repo,
                      delivery: repo.delivery ?? snapshot.requirement.deliveries?.[repo.repo_id] ?? null,
                    }}
                    localAcs={localAcs}
                    onOpenDetail={openRepoDetail}
                    onDelivered={(next) => {
                      onUpdateSnapshot(next);
                      void loadOverview();
                    }}
                  />
                );
              })}
            </div>
          </section>
        </div>
      )}

      {/* Tab 2: Deep Code Diff, Test Cases, Review Findings & Technical Artifacts */}
      {subTab === "details" && (
        <>
          {renderRepoSwitcher()}
          {renderSelectedRepoBody(detailArtifact)}
        </>
      )}

      {/* Secondary Drawer: AI Process Retro (Out of the acceptance critical path) */}
      <Drawer
        open={retroOpen}
        size="lg"
        title="AI 效能复盘（可选）"
        subtitle="用于评估 AgentForge 本次执行的耗时、重试与角色配置是否需要调优，不影响业务需求验收。"
        onClose={() => setRetroOpen(false)}
      >
        <div id="requirement-review">
          <RequirementReviewPanel
            snapshot={snapshot}
            onSelectRepo={(repoId) => {
              setRetroOpen(false);
              openRepoDetail(repoId, "$diff");
            }}
          />
        </div>
      </Drawer>
    </div>
  );
}
