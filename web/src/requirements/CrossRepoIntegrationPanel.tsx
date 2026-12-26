import { useMemo, useRef, useState, type ClipboardEvent, type FormEvent } from "react";
import {
  requirementsApi,
  type CrossRepoIntegrationSummary,
  type IntegrationFeedbackRecord,
  type RequirementStatus,
} from "../api/requirements";
import { CopyChip } from "../components/CopyChip";
import { Drawer } from "../components/Drawer";
import { IconCheckCircle } from "../components/Icons";
import {
  ImageAttachmentBar,
  appendUniqueFiles,
  extractPastedImages,
} from "../components/ImageAttachmentBar";
import { formatDateTime, type Tone } from "../run/model";

const integrationStatusMeta: Record<
  CrossRepoIntegrationSummary["status"],
  { label: string; tone: Tone }
> = {
  not_applicable: { label: "无需联调", tone: "neutral" },
  waiting_repos: { label: "等待各仓完成", tone: "active" },
  pending: { label: "待联调验收", tone: "warning" },
  stale: { label: "有新版本待复测", tone: "warning" },
  passed: { label: "联调已通过", tone: "good" },
  issue_open: { label: "待确认修复", tone: "danger" },
  fixing: { label: "定向修复中", tone: "active" },
};

const classificationLabel: Record<
  "single_repo" | "multi_repo" | "contract_or_spec" | "environment",
  { label: string; tone: Tone }
> = {
  single_repo: { label: "单仓实现缺陷", tone: "danger" },
  multi_repo: { label: "多仓联动问题", tone: "danger" },
  contract_or_spec: { label: "契约 / 参考仓 / 规格问题", tone: "warning" },
  environment: { label: "运行环境 / 配置问题", tone: "neutral" },
};

const feedbackStatusLabel: Record<
  IntegrationFeedbackRecord["status"],
  { label: string; tone: Tone }
> = {
  triaged: { label: "待确认修复", tone: "danger" },
  dispatched: { label: "已派发修复", tone: "active" },
  resolved: { label: "已解决", tone: "good" },
  dismissed: { label: "已忽略", tone: "neutral" },
};

function FeedbackTriageCard({
  requirementId,
  feedback,
  writableRepos,
  entryMode,
  onUpdate,
}: {
  requirementId: string;
  feedback: IntegrationFeedbackRecord;
  writableRepos: string[];
  entryMode: string;
  onUpdate: (next: RequirementStatus) => void;
}) {
  const recommendedRepos = useMemo(
    () =>
      (feedback.triage?.fix_plans ?? [])
        .filter((fp) => fp.action === "fix" && writableRepos.includes(fp.repo_id))
        .map((fp) => fp.repo_id),
    [feedback.triage, writableRepos],
  );
  const [selectedRepos, setSelectedRepos] = useState<string[]>(() =>
    recommendedRepos.length > 0 ? recommendedRepos : [],
  );
  const [instructionsByRepo, setInstructionsByRepo] = useState<Record<string, string>>(() => {
    const initial: Record<string, string> = {};
    for (const fp of feedback.triage?.fix_plans ?? []) {
      initial[fp.repo_id] = fp.instructions || fp.summary;
    }
    return initial;
  });
  const [expanded, setExpanded] = useState(feedback.status === "triaged");
  const [busy, setBusy] = useState<"" | "fix" | "dismiss">("");
  const [error, setError] = useState("");

  const stMeta = feedbackStatusLabel[feedback.status];
  const clsMeta = feedback.triage ? classificationLabel[feedback.triage.classification] : null;
  const canDispatch = feedback.status === "triaged" && entryMode !== "verify";

  const toggleRepo = (repoId: string) => {
    setSelectedRepos((prev) =>
      prev.includes(repoId) ? prev.filter((r) => r !== repoId) : [...prev, repoId],
    );
  };

  const handleDispatchFix = async () => {
    setBusy("fix");
    setError("");
    try {
      const custom: Record<string, string> = {};
      for (const repoId of selectedRepos) {
        const text = (instructionsByRepo[repoId] ?? "").trim();
        if (text) custom[repoId] = text;
      }
      const next = await requirementsApi.dispatchIntegrationFix(
        requirementId,
        feedback.feedback_id,
        {
          repo_ids: selectedRepos,
          custom_instructions: custom,
        },
      );
      onUpdate(next);
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusy("");
    }
  };

  const handleDismiss = async () => {
    setBusy("dismiss");
    setError("");
    try {
      const next = await requirementsApi.dismissIntegrationFeedback(
        requirementId,
        feedback.feedback_id,
      );
      onUpdate(next);
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusy("");
    }
  };

  return (
    <article className={`ac-item-card tone-${stMeta.tone}`}>
      <div className="ac-item-head">
        <div className="ac-item-title-block">
          <div className="inline-actions" style={{ gap: 6, flexWrap: "wrap" }}>
            <span className={`badge ${stMeta.tone}`}>
              <span className="badge-dot" aria-hidden="true" />
              {stMeta.label}
            </span>
            <span className={`badge ${feedback.source === "e2e" ? "active" : ""}`}>{feedback.source === "e2e" ? "E2E 验收反馈" : "人工联调反馈"}</span>
            {clsMeta && <span className={`badge ${clsMeta.tone}`}>{clsMeta.label}</span>}
            {feedback.dispatched_repos.length > 0 && (
              <span className="meta-tag">已派发：{feedback.dispatched_repos.join(", ")}</span>
            )}
            <span className="muted" style={{ fontSize: 12 }}>
              {formatDateTime(feedback.created_at)}
            </span>
          </div>
          <p className="ac-item-desc" style={{ marginTop: 4 }}>
            {feedback.description}
          </p>
        </div>
        <button
          type="button"
          className="ghost compact"
          aria-expanded={expanded}
          onClick={() => setExpanded((v) => !v)}
        >
          {expanded ? "收起" : "详情"}
        </button>
      </div>

      {expanded && (
        <div className="ac-item-body form-stack" style={{ gap: 10 }}>
          {feedback.logs && (
            <div className="integration-cmd-box">
              <span className="field-hint">报错日志 / 接口响应</span>
              <pre className="req-source mono">{feedback.logs}</pre>
            </div>
          )}

          {feedback.attachments.length > 0 && (
            <div className="image-thumb-grid">
              {feedback.attachments.map((att) => {
                const srcUrl = requirementsApi.evidenceAttachmentRawUrl(
                  requirementId,
                  att.attachment_id,
                );
                return (
                  <a
                    key={att.attachment_id}
                    href={srcUrl}
                    target="_blank"
                    rel="noreferrer"
                    className="image-thumb-card"
                  >
                    <img src={srcUrl} alt={att.name} loading="lazy" />
                    <span className="image-thumb-caption">{att.name}</span>
                  </a>
                );
              })}
            </div>
          )}

          {feedback.triage_error && (
            <p className="notice warning" style={{ margin: 0 }}>
              AI 自动分诊失败：{feedback.triage_error}（你仍可手动勾选需要修复的仓库并填写说明）
            </p>
          )}

          {feedback.triage && (
            <div className="integration-cmd-box form-stack" style={{ gap: 6 }}>
              <div className="inline-actions" style={{ gap: 6 }}>
                <strong style={{ fontSize: 13 }}>AI 跨仓根因诊断</strong>
                {feedback.triage.affected_repos.length > 0 && (
                  <span className="muted" style={{ fontSize: 12 }}>
                    涉及仓库：{feedback.triage.affected_repos.join("、")}
                  </span>
                )}
              </div>
              <p style={{ margin: 0, fontSize: 13 }}>{feedback.triage.root_cause_summary}</p>
              <p className="muted" style={{ margin: 0, fontSize: 12 }}>
                建议下一步：{feedback.triage.recommended_next_step}
              </p>
            </div>
          )}

          {canDispatch && (
            <div className="form-stack" style={{ gap: 8 }}>
              <span className="field-hint">
                选择要自动派发增量修复的仓库（确认后将进入对应仓库的 Stage 2 修复并重新走完 Stage 3 验收）：
              </span>
              {writableRepos.map((repoId) => {
                const fp = feedback.triage?.fix_plans.find((p) => p.repo_id === repoId);
                const checked = selectedRepos.includes(repoId);
                return (
                  <div
                    key={repoId}
                    className="integration-cmd-box form-stack"
                    style={{ gap: 6 }}
                  >
                    <label className="inline-actions" style={{ gap: 8, cursor: "pointer" }}>
                      <input
                        type="checkbox"
                        checked={checked}
                        disabled={busy !== ""}
                        onChange={() => toggleRepo(repoId)}
                      />
                      <code className="file-chip">{repoId}</code>
                      {fp?.action === "fix" && <span className="badge active">AI 建议修复</span>}
                      {fp?.summary && (
                        <span className="muted" style={{ fontSize: 12 }}>
                          {fp.summary}
                        </span>
                      )}
                    </label>
                    {checked && (
                      <textarea
                        rows={3}
                        value={instructionsByRepo[repoId] ?? ""}
                        disabled={busy !== ""}
                        onChange={(e) =>
                          setInstructionsByRepo((prev) => ({
                            ...prev,
                            [repoId]: e.target.value,
                          }))
                        }
                        placeholder={`填写派发给 ${repoId} 的定向修复指令…`}
                      />
                    )}
                  </div>
                );
              })}

              <div className="inline-actions" style={{ gap: 8 }}>
                <button
                  type="button"
                  className="primary compact"
                  disabled={busy !== "" || selectedRepos.length === 0}
                  onClick={() => void handleDispatchFix()}
                >
                  {busy === "fix"
                    ? "正在派发修复…"
                    : `确认并自动修复（${selectedRepos.length} 仓）`}
                </button>
                <button
                  type="button"
                  className="ghost compact"
                  disabled={busy !== ""}
                  onClick={() => void handleDismiss()}
                >
                  {busy === "dismiss" ? "处理中…" : "忽略此问题"}
                </button>
              </div>
            </div>
          )}

          {error && (
            <p className="notice danger" role="alert" style={{ margin: 0 }}>
              {error}
            </p>
          )}
        </div>
      )}
    </article>
  );
}

export function CrossRepoIntegrationPanel({
  snapshot,
  onUpdate,
}: {
  snapshot: RequirementStatus;
  onUpdate: (next: RequirementStatus) => void;
}) {
  const cross = snapshot.cross_repo_integration;
  const id = snapshot.requirement.requirement_id;
  const plan = snapshot.requirement.plan;
  const [feedbackOpen, setFeedbackOpen] = useState(false);
  const [description, setDescription] = useState("");
  const [logs, setLogs] = useState("");
  const [manual, setManual] = useState(true);
  const [images, setImages] = useState<File[]>([]);
  const [busy, setBusy] = useState<"" | "approve" | "feedback">("");
  const [error, setError] = useState("");
  const pasteSeqRef = useRef(1);

  if (!cross || (!cross.required && cross.feedbacks.length === 0)) return null;

  const meta = integrationStatusMeta[cross.status];
  const writableRepos = (plan?.repositories ?? [])
    .filter((r) => r.role === "write")
    .map((r) => r.repo_id);
  const allRepoIds = (plan?.repositories ?? []).map((r) => r.repo_id);

  const handleApprove = async () => {
    setBusy("approve");
    setError("");
    try {
      onUpdate(await requirementsApi.approveIntegration(id));
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusy("");
    }
  };

  const handleFeedbackPaste = (event: ClipboardEvent) => {
    if (busy !== "") return;
    const pasted = extractPastedImages(event, () => pasteSeqRef.current++, "联调问题截图");
    if (pasted.length > 0) {
      setImages((prev) => appendUniqueFiles(prev, pasted));
    }
  };

  const handleSubmitFeedback = async (event: FormEvent) => {
    event.preventDefault();
    if (!description.trim()) return;
    setBusy("feedback");
    setError("");
    try {
      const next = await requirementsApi.submitIntegrationFeedback(
        id,
        description.trim(),
        logs.trim(),
        images,
        manual,
      );
      onUpdate(next);
      setFeedbackOpen(false);
      setDescription("");
      setLogs("");
      setImages([]);
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusy("");
    }
  };

  return (
    <section
      className="panel form-stack"
      aria-label={cross.required ? "跨仓联调验收" : "故障诊断与定向修复"}
    >
      <div className="section-heading">
        <div className="inline-actions" style={{ gap: 8 }}>
          <h3>{cross.required ? "跨仓联调验收" : "故障诊断与定向修复"}</h3>
          <span className={`badge ${meta.tone}`}>
            {cross.status === "passed" ? (
              <IconCheckCircle size={13} />
            ) : (
              <span className="badge-dot" aria-hidden="true" />
            )}
            <span>{meta.label}</span>
          </span>
        </div>
        {cross.required && cross.ready && (
          <div className="inline-actions" style={{ gap: 8 }}>
            {cross.status !== "passed" && (
              <button
                type="button"
                className="primary compact"
                disabled={busy !== ""}
                onClick={() => void handleApprove()}
              >
                {busy === "approve" ? "确认中…" : "联调通过"}
              </button>
            )}
            <button
              type="button"
              className="secondary compact"
              disabled={busy !== ""}
              onClick={() => {
                setError("");
                setFeedbackOpen(true);
              }}
            >
              反馈联调问题
            </button>
          </div>
        )}
      </div>

      <p className="muted" style={{ margin: 0, fontSize: 13 }}>
        {cross.status === "passed" && cross.approval
          ? `已于 ${formatDateTime(cross.approval.approved_at)} 确认当前版本组合联调通过，可直接合入交付。`
          : cross.status === "stale"
            ? "相关仓库已产出新受验版本，请在本地或 E2E 环境复测以下分支/提交，确认无误后点击「联调通过」，发现问题可提交反馈并选择修复仓库。"
            : cross.status === "fixing"
              ? "已按联调反馈向相关仓库派发增量修复，等待对应仓库完成修复与仓内重验后再次联调。"
              : cross.status === "issue_open"
                ? "请选择修复仓库并确认派发，或忽略该反馈。"
                : cross.ready
                  ? "各仓库仓内验收已全部通过。请在本地或集成/E2E 环境拉取以下分支联调：没问题直接点「联调通过」；有问题点「反馈联调问题」附报错与截图，选择修复仓库或使用 AI 辅助定位。"
                  : "等待所有相关仓库完成仓内验收后解锁跨仓联调。"}
      </p>

      <div className="ac-version-strip">
        {allRepoIds.map((repoId) => {
          const sha = cross.expected_versions[repoId];
          const branch = cross.repo_branches[repoId];
          if (!sha) {
            return (
              <span key={repoId} className="meta-tag muted">
                {repoId} · 等待仓内验收
              </span>
            );
          }
          return (
            <CopyChip
              key={repoId}
              text={branch ? `git checkout ${branch}` : sha}
              display={branch ? `${repoId}: ${branch} (${sha.slice(0, 8)})` : `${repoId}@${sha.slice(0, 8)}`}
              label={branch ? `复制切换命令 git checkout ${branch}` : `复制 ${repoId} 受验提交 ${sha}`}
            />
          );
        })}
      </div>

      {error && !feedbackOpen && (
        <p className="notice danger" role="alert" style={{ margin: 0 }}>
          {error}
        </p>
      )}

      {cross.feedbacks.length > 0 && (
        <div className="form-stack" style={{ gap: 10 }}>
          {cross.feedbacks.map((fb) => (
            <FeedbackTriageCard
              key={fb.feedback_id}
              requirementId={id}
              feedback={fb}
              writableRepos={writableRepos}
              entryMode={snapshot.requirement.entry_mode ?? "standard"}
              onUpdate={onUpdate}
            />
          ))}
        </div>
      )}

      <Drawer
        open={feedbackOpen}
        size="md"
        title="反馈跨仓联调问题"
        subtitle="贴入报错现象、日志或截图，提交后勾选要修复的仓库。归属不明确时可启用 AI 分诊。"
        footer={
          <div className="inline-actions">
            <button
              type="button"
              className="secondary"
              disabled={busy !== ""}
              onClick={() => setFeedbackOpen(false)}
            >
              取消
            </button>
            <button
              type="submit"
              form="integration-feedback-form"
              className="primary"
              disabled={busy !== "" || !description.trim()}
            >
              {busy === "feedback" ? "处理中…" : manual ? "提交并选择仓库" : "提交并 AI 诊断"}
            </button>
          </div>
        }
        onClose={() => {
          if (busy === "") setFeedbackOpen(false);
        }}
      >
        {error && (
          <p className="notice danger" role="alert">
            {error}
          </p>
        )}
        <form
          id="integration-feedback-form"
          className="form-stack"
          onPaste={handleFeedbackPaste}
          onSubmit={handleSubmitFeedback}
        >
          <label><input type="checkbox" checked={!manual} onChange={e => setManual(!e.target.checked)} /> 使用 AI 辅助定位</label>
          <label className="field-label">
            <span>问题现象描述（必填）</span>
            <textarea
              required
              rows={4}
              value={description}
              disabled={busy !== ""}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="例如：点击筛选「只看空闲器材」后页面显示共 NaN 台器材，后端返回的是 totalCount 但前端好像读了 total…"
            />
          </label>
          <label className="field-label">
            <span>报错日志 / F12 接口响应 / E2E 失败输出（可选）</span>
            <textarea
              rows={5}
              className="mono"
              value={logs}
              disabled={busy !== ""}
              onChange={(e) => setLogs(e.target.value)}
              placeholder="粘贴控制台报错堆栈、HTTP 状态码与响应 JSON、或 Playwright/E2E 失败日志…"
            />
          </label>
          <ImageAttachmentBar
            images={images}
            disabled={busy !== ""}
            label="附带页面或抓包截图（可选，支持直接 Ctrl+V 粘贴）"
            onAdd={(incoming) => setImages((prev) => appendUniqueFiles(prev, incoming))}
            onRemove={(idx) => setImages((prev) => prev.filter((_, i) => i !== idx))}
          />
        </form>
      </Drawer>
    </section>
  );
}
