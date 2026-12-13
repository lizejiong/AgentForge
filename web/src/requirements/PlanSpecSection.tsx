import { useMemo, useRef, useState, type ClipboardEvent, type FormEvent } from "react";
import {
  requirementsApi,
  type DeliveryPlan,
  type IntegrationPreset,
  type RequirementRecord,
} from "../api/requirements";
import {
  IconAlert,
  IconCheck,
  IconCheckCircle,
  IconCopy,
  IconFileText,
  IconRefresh,
} from "../components/Icons";
import {
  ImageAttachmentBar,
  appendUniqueFiles,
  extractPastedImages,
} from "../components/ImageAttachmentBar";
import { MarkdownContent } from "../components/MarkdownContent";

interface Props {
  record: RequirementRecord;
  approved: boolean;
  plan: DeliveryPlan | null;
  prdMarkdown: string;
  tdMarkdown: string;
  tdDirty: boolean;
  integrationPresets?: IntegrationPreset[];
  dirty: boolean;
  pending: string;
  onChangePlan: (next: DeliveryPlan) => void;
  onChangeTd: (next: string) => void;
  onAnalyze: (feedback?: string, images?: File[]) => Promise<boolean> | void;
  onGenerateTd: (feedback?: string, images?: File[]) => Promise<boolean> | void;
  onSaveDraft: () => void;
  onSaveTd: () => void;
  onApprove: () => void;
}

function escapeCell(text: string): string {
  return text.replace(/\|/g, "\\|").replace(/\s+/g, " ").trim();
}

/** Deterministic client-side preview matching backend `render_enterprise_prd`. */
function renderPrdPreview(record: RequirementRecord, plan: DeliveryPlan): string {
  const candidateById = new Map(record.candidates.map((c) => [c.repo_id, c]));
  const upstreamMap = new Map<string, string[]>();
  for (const r of plan.repositories) upstreamMap.set(r.repo_id, []);
  for (const dep of plan.dependencies) {
    const list = upstreamMap.get(dep.consumer) ?? [];
    list.push(dep.producer);
    upstreamMap.set(dep.consumer, list);
  }

  const statusLabel = record.approved_at ? "已冻结" : "草稿（待审批）";
  const repoSummary = plan.repositories
    .map((r) => `\`${r.repo_id}\`（${r.role === "write" ? "改动" : "只读参考"}）`)
    .join("、");

  const lines: string[] = [
    `# ${record.title}`,
    "",
    "| 属性 | 内容 |",
    "| --- | --- |",
    `| **需求编号** | \`${record.requirement_id}\`（v${record.version}） |`,
    `| **所属项目** | \`${record.project_id}\` |`,
    `| **状态** | ${statusLabel} |`,
    `| **涉及仓库** | ${repoSummary} |`,
    "",
    "## 1. 背景与目标",
    "",
    `- **核心目标**：${plan.goal}`,
  ];
  const nonGoals = (plan.non_goals ?? []).map((g) => g.trim()).filter(Boolean);
  if (nonGoals.length > 0) {
    lines.push("- **非目标（Out of Scope）**：");
    for (const item of nonGoals) lines.push(`  - ${item}`);
  } else {
    lines.push("- **非目标（Out of Scope）**：无额外排除范围说明。");
  }

  const singleRepo = plan.repositories.length === 1;
  if (singleRepo) {
    lines.push(
      "",
      "## 2. 仓库范围",
      "",
      "| 仓库 | 角色 | 基准分支 | 负责范围 |",
      "| --- | --- | --- | --- |",
    );
    for (const repo of plan.repositories) {
      const cand = candidateById.get(repo.repo_id);
      const baseRef = cand ? `\`${cand.base_ref}\`` : "—";
      const roleText = repo.role === "write" ? "改动" : "只读参考";
      lines.push(`| \`${repo.repo_id}\` | ${roleText} | ${baseRef} | ${escapeCell(repo.scope)} |`);
    }
  } else {
    lines.push(
      "",
      "## 2. 仓库范围与执行顺序",
      "",
      "| 仓库 | 角色 | 基准分支 | 负责范围 | 前置依赖 |",
      "| --- | --- | --- | --- | --- |",
    );
    for (const repo of plan.repositories) {
      const cand = candidateById.get(repo.repo_id);
      const baseRef = cand ? `\`${cand.base_ref}\`` : "—";
      const roleText = repo.role === "write" ? "改动" : "只读参考";
      const upstreams = upstreamMap.get(repo.repo_id) ?? [];
      const depText = upstreams.length
        ? upstreams.map((u) => `\`${u}\``).join("、")
        : repo.role === "reference"
          ? "—"
          : "无（可并行）";
      lines.push(`| \`${repo.repo_id}\` | ${roleText} | ${baseRef} | ${escapeCell(repo.scope)} | ${depText} |`);
    }
  }

  lines.push("", "## 3. 需求清单", "");
  for (const item of plan.requirements) {
    const reposTag = item.repo_ids.map((rid) => `\`${rid}\``).join("、");
    lines.push(`### ${item.id} · ${item.title}`);
    if (!singleRepo) lines.push(`- **涉及仓库**：${reposTag}`);
    lines.push(`- **详细规则**：${item.description}`);
    lines.push("");
  }

  lines.push(singleRepo ? "## 4. 接口与数据契约" : "## 4. 接口与跨仓契约", "");
  if (plan.contracts.length > 0) {
    for (const contract of plan.contracts) {
      const reposTag = contract.repo_ids.map((rid) => `\`${rid}\``).join("、");
      lines.push(`### \`${contract.id}\`（${reposTag}）`, "", contract.content.trim(), "");
    }
  } else {
    lines.push(singleRepo ? "无额外接口契约说明。" : "无跨仓共享契约变更。", "");
  }

  const hasIntegration = plan.acceptance.some((ac) => ac.scope === "integration");
  if (singleRepo && !hasIntegration) {
    lines.push(
      "## 5. 验收标准",
      "",
      "| 编号 | 级别 | 关联需求 | 验收条件 |",
      "| --- | --- | --- | --- |",
    );
    for (const ac of plan.acceptance) {
      const level = ac.required ? "必选" : "可选";
      const reqsText = ac.req_ids.map((rid) => `\`${rid}\``).join(", ");
      lines.push(`| \`${ac.id}\` | ${level} | ${reqsText} | ${escapeCell(ac.description)} |`);
    }
  } else {
    lines.push(
      "## 5. 验收标准",
      "",
      "| 编号 | 级别 | 范围 | 涉及仓库 | 关联需求 | 验收条件 |",
      "| --- | --- | --- | --- | --- | --- |",
    );
    for (const ac of plan.acceptance) {
      const level = ac.required ? "必选" : "可选";
      const scopeText = ac.scope === "integration" ? "跨仓联调" : "仓内";
      const reposText = ac.repo_ids.map((rid) => `\`${rid}\``).join(", ");
      const reqsText = ac.req_ids.map((rid) => `\`${rid}\``).join(", ");
      lines.push(`| \`${ac.id}\` | ${level} | ${scopeText} | ${reposText} | ${reqsText} | ${escapeCell(ac.description)} |`);
    }
  }

  lines.push("", "## 6. 澄清与决策记录", "");
  if (plan.clarifications.length > 0) {
    plan.clarifications.forEach((item, idx) => {
      const qid = item.id?.trim() || `Q-${idx + 1}`;
      lines.push(`- **${qid}**：${item.question}`);
      if (item.recommended?.trim()) lines.push(`  - 推荐方案：${item.recommended.trim()}`);
      lines.push(`  - **最终结论**：${item.decision.trim() || "（待人工确认）"}`);
    });
  } else {
    lines.push("无待澄清事项。");
  }

  const images = record.sources.filter((s) => s.kind === "image");
  if (images.length > 0) {
    lines.push("", "## 7. 参考截图", "");
    for (const img of images) {
      lines.push(`- \`${img.source_id}\` · ${img.name}`);
    }
  }

  return lines.join("\n").trimEnd() + "\n";
}

export function PlanSpecSection({
  record,
  approved,
  plan,
  prdMarkdown,
  tdMarkdown,
  tdDirty,
  integrationPresets = [],
  dirty,
  pending,
  onChangePlan,
  onChangeTd,
  onAnalyze,
  onGenerateTd,
  onSaveDraft,
  onSaveTd,
  onApprove,
}: Props) {
  const [feedback, setFeedback] = useState("");
  const [feedbackImages, setFeedbackImages] = useState<File[]>([]);
  const [tdFeedback, setTdFeedback] = useState("");
  const [tdFeedbackImages, setTdFeedbackImages] = useState<File[]>([]);
  const [editingTd, setEditingTd] = useState(false);
  const [copied, setCopied] = useState(false);
  const [copiedTd, setCopiedTd] = useState(false);
  const pasteSeqRef = useRef(1);

  const handleFeedbackPaste = (event: ClipboardEvent) => {
    if (pending) return;
    const pasted = extractPastedImages(event, () => pasteSeqRef.current++, "PRD修订截图");
    if (pasted.length > 0) {
      setFeedbackImages((prev) => appendUniqueFiles(prev, pasted));
    }
  };

  const handleTdFeedbackPaste = (event: ClipboardEvent) => {
    if (pending) return;
    const pasted = extractPastedImages(event, () => pasteSeqRef.current++, "TD修订截图");
    if (pasted.length > 0) {
      setTdFeedbackImages((prev) => appendUniqueFiles(prev, pasted));
    }
  };

  const hasTd = Boolean(tdMarkdown.trim());

  const editable = !approved;
  const images = useMemo(() => record.sources.filter((s) => s.kind === "image"), [record.sources]);
  const textSources = useMemo(() => record.sources.filter((s) => s.kind === "text"), [record.sources]);

  const effectiveMarkdown = useMemo(() => {
    if (!plan) return "";
    if (!dirty && prdMarkdown) return prdMarkdown;
    return renderPrdPreview(record, plan);
  }, [record, plan, dirty, prdMarkdown]);

  const unresolvedClarifications = useMemo(
    () =>
      plan
        ? plan.clarifications
            .map((item, idx) => ({ item, idx }))
            .filter(({ item }) => !item.decision.trim())
        : [],
    [plan],
  );

  const integrationAcs = useMemo(
    () =>
      plan
        ? plan.acceptance
            .map((ac, idx) => ({ ac, idx }))
            .filter(({ ac }) => ac.scope === "integration")
        : [],
    [plan],
  );

  const writableCount = plan ? plan.repositories.filter((r) => r.role === "write").length : 0;

  const updateClarification = (idx: number, decision: string) => {
    if (!plan) return;
    onChangePlan({
      ...plan,
      clarifications: plan.clarifications.map((c, i) => (i === idx ? { ...c, decision } : c)),
    });
  };

  const acceptAllRecommended = () => {
    if (!plan) return;
    onChangePlan({
      ...plan,
      clarifications: plan.clarifications.map((c) =>
        !c.decision.trim() && c.recommended.trim() ? { ...c, decision: c.recommended.trim() } : c,
      ),
    });
  };

  const updateIntegrationCommand = (idx: number, command: string) => {
    if (!plan) return;
    onChangePlan({
      ...plan,
      acceptance: plan.acceptance.map((ac, i) => (i === idx ? { ...ac, command } : ac)),
    });
  };

  const handleCopyPrd = async () => {
    if (!effectiveMarkdown) return;
    try {
      await navigator.clipboard.writeText(effectiveMarkdown);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // Ignore clipboard failures in restricted contexts.
    }
  };

  const handleDownloadPrd = () => {
    if (!effectiveMarkdown) return;
    const blob = new Blob([effectiveMarkdown], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `${record.requirement_id}-v${record.version}-PRD.md`;
    link.click();
    URL.revokeObjectURL(url);
  };

  const submitRevision = async (event: FormEvent) => {
    event.preventDefault();
    if ((!feedback.trim() && feedbackImages.length === 0) || pending) return;
    const ok = await onAnalyze(feedback.trim(), feedbackImages);
    if (ok !== false) {
      setFeedback("");
      setFeedbackImages([]);
    }
  };

  const submitTdRevision = async (event: FormEvent) => {
    event.preventDefault();
    if ((!tdFeedback.trim() && tdFeedbackImages.length === 0) || pending) return;
    const ok = await onGenerateTd(tdFeedback.trim(), tdFeedbackImages);
    if (ok !== false) {
      setTdFeedback("");
      setTdFeedbackImages([]);
      setEditingTd(false);
    }
  };

  const handleCopyTd = async () => {
    if (!tdMarkdown.trim()) return;
    try {
      await navigator.clipboard.writeText(tdMarkdown);
      setCopiedTd(true);
      window.setTimeout(() => setCopiedTd(false), 1800);
    } catch {
      // Ignore clipboard failures in restricted contexts.
    }
  };

  const handleDownloadTd = () => {
    if (!tdMarkdown.trim()) return;
    const blob = new Blob([tdMarkdown], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `${record.requirement_id}-v${record.version}-TD.md`;
    link.click();
    URL.revokeObjectURL(url);
  };

  const renderSourceAttachments = (defaultOpen = false) => (
    <div className="form-stack" style={{ gap: 12 }}>
      {images.length > 0 && (
        <div className="prd-image-strip">
          <div className="section-heading">
            <h3>附带参考截图（{images.length}）</h3>
            <span className="field-hint">已直接提供给 AI 分析与后续实现参考</span>
          </div>
          <div className="image-thumb-grid">
            {images.map((img) => {
              const srcUrl = requirementsApi.sourceRawUrl(record.requirement_id, img.source_id);
              return (
                <a
                  key={img.source_id}
                  href={srcUrl}
                  target="_blank"
                  rel="noreferrer"
                  className="image-thumb-card"
                  title={`点击查看大图：${img.name}`}
                >
                  <img src={srcUrl} alt={img.name} loading="lazy" />
                  <span className="image-thumb-caption">
                    <code className="mono">{img.source_id}</code> {img.name}
                  </span>
                </a>
              );
            })}
          </div>
        </div>
      )}

      {textSources.length > 0 && (
        <details className="req-details" open={defaultOpen}>
          <summary>原始输入资料对照（{textSources.length} 份）</summary>
          <div className="form-stack" style={{ gap: 10, marginTop: 10 }}>
            {textSources.map((src) => (
              <div key={src.source_id} className="spec-card">
                <div className="spec-card-head">
                  <div className="inline-actions" style={{ gap: 6 }}>
                    <IconFileText size={14} className="muted" />
                    <strong>{src.name}</strong>
                    <code className="muted">{src.source_id}</code>
                  </div>
                </div>
                {src.notes.map((note, idx) => (
                  <p key={idx} className="notice warning" style={{ margin: 0 }}>
                    {note}
                  </p>
                ))}
                <pre className="req-source">{src.content || "（空文件）"}</pre>
              </div>
            ))}
          </div>
        </details>
      )}
    </div>
  );

  // State 1: Draft created, not analyzed yet
  if (!plan) {
    return (
      <div className="spec-pane">
        <section className="panel spec-gate-bar">
          <div className="spec-gate-row">
            <div className="spec-gate-lead">
              <div className="inline-actions">
                <h2>等待生成统一标准 PRD</h2>
                <span className="badge active">
                  {record.sources.length} 份资料 · {record.candidates.length} 个候选仓
                </span>
              </div>
              <p className="muted" style={{ margin: 0 }}>
                AI 将只读查阅原始资料（含截图）与目标仓库代码，整理输出统一格式的企业标准多仓 PRD。
              </p>
            </div>
            <button
              type="button"
              className="primary"
              disabled={Boolean(pending)}
              onClick={() => onAnalyze()}
            >
              {pending === "正在分析…" ? pending : "分析并生成统一 PRD"}
            </button>
          </div>
        </section>

        <section className="panel form-stack">{renderSourceAttachments(true)}</section>
      </div>
    );
  }

  const hasAutoAcceptable = unresolvedClarifications.some(({ item }) => item.recommended?.trim());

  return (
    <div className="spec-pane">
      {/* 1. Approval & Gate Bar */}
      <section className="panel spec-gate-bar" aria-label="PRD 审批门禁">
        <div className="spec-gate-row">
          <div className="spec-gate-lead">
            <div className="inline-actions">
              {approved ? (
                <span className="badge good">
                  <IconCheckCircle size={13} />
                  已冻结 v{record.version}
                </span>
              ) : unresolvedClarifications.length > 0 ? (
                <span className="badge warning">
                  <IconAlert size={13} />
                  {unresolvedClarifications.length} 项待澄清确认
                </span>
              ) : !hasTd ? (
                <span className="badge good">
                  <IconCheck size={13} />
                  PRD 已就绪 · 下一步生成技术设计 (TD)
                </span>
              ) : (
                <span className="badge good">
                  <IconCheck size={13} />
                  PRD 与 TD 已就绪，可批准冻结
                </span>
              )}
              <span className="muted" style={{ fontSize: 12.5 }}>
                {writableCount} 个改动仓 · {plan.requirements.length} 条需求 · {plan.acceptance.length} 项验收
                {plan.contracts.length > 0 ? ` · ${plan.contracts.length} 份契约` : ""}
              </span>
            </div>
          </div>

          <div className="inline-actions">
            <button type="button" className="secondary compact" onClick={() => void handleCopyPrd()}>
              {copied ? <IconCheck size={13} /> : <IconCopy size={13} />}
              <span>{copied ? "已复制" : "复制 PRD"}</span>
            </button>
            <button type="button" className="secondary compact" onClick={handleDownloadPrd}>
              <IconFileText size={13} />
              <span>下载 .md</span>
            </button>
            {editable && dirty && (
              <button
                type="button"
                className="secondary compact"
                disabled={Boolean(pending)}
                onClick={onSaveDraft}
              >
                {pending === "正在保存…" ? pending : "保存草稿"}
              </button>
            )}
            {editable && !hasTd && (
              <button
                type="button"
                className="primary"
                disabled={Boolean(pending) || unresolvedClarifications.length > 0}
                onClick={() => void onGenerateTd()}
                title={
                  unresolvedClarifications.length > 0
                    ? "请先确认所有待澄清项再生成技术设计"
                    : "基于当前 PRD 与仓库源码生成技术设计文档 (TD)"
                }
              >
                {pending === "正在生成 TD…" ? pending : "生成技术设计 (TD)"}
              </button>
            )}
            {editable && (
              <button
                type="button"
                className={hasTd ? "primary" : "secondary"}
                disabled={Boolean(pending) || unresolvedClarifications.length > 0}
                onClick={onApprove}
                title={
                  unresolvedClarifications.length > 0
                    ? "请先确认所有待澄清项再批准"
                    : hasTd
                      ? "冻结 PRD 与 TD，并准备派发各仓全自动执行"
                      : "跳过 TD，直接冻结 PRD 并派发执行"
                }
              >
                {pending === "正在审批…"
                  ? pending
                  : hasTd
                    ? "批准并冻结 PRD 与 TD"
                    : "直接批准 PRD"}
              </button>
            )}
          </div>
        </div>

        {/* 2. Quick Clarification Resolution (only while editable and clarifications exist) */}
        {editable && plan.clarifications.length > 0 && (
          <div className="spec-gate-clarify-list">
            <div className="section-heading">
              <h3>澄清与决策确认（{plan.clarifications.length - unresolvedClarifications.length}/{plan.clarifications.length}）</h3>
              {hasAutoAcceptable && (
                <button
                  type="button"
                  className="secondary compact"
                  onClick={acceptAllRecommended}
                >
                  <IconCheck size={13} />
                  <span>一键采纳全部推荐方案</span>
                </button>
              )}
            </div>
            {plan.clarifications.map((item, idx) => {
              const resolved = Boolean(item.decision.trim());
              const qid = item.id?.trim() || `Q-${idx + 1}`;
              return (
                <div
                  key={`${qid}-${idx}`}
                  className={`clarify-quick-card ${resolved ? "resolved" : ""}`.trim()}
                >
                  <div className="clarify-quick-q">
                    <span className={`badge ${resolved ? "good" : "warning"}`}>{qid}</span>
                    <strong>{item.question}</strong>
                  </div>
                  {item.recommended?.trim() && (
                    <div className="clarify-recommended-row">
                      <span className="muted">推荐方案：{item.recommended.trim()}</span>
                      {item.decision.trim() !== item.recommended.trim() && (
                        <button
                          type="button"
                          className="text-button"
                          style={{ minHeight: 22, padding: "0 6px", fontSize: 12 }}
                          onClick={() => updateClarification(idx, item.recommended.trim())}
                        >
                          采纳推荐
                        </button>
                      )}
                    </div>
                  )}
                  <input
                    value={item.decision}
                    placeholder="填写最终决策结论（批准前必填）…"
                    onChange={(event) => updateClarification(idx, event.target.value)}
                  />
                </div>
              );
            })}
          </div>
        )}

        {/* 3. Integration command binding (only when editable and integration ACs exist) */}
        {editable && integrationAcs.length > 0 && (
          <div className="spec-gate-clarify-list">
            <div className="section-heading">
              <h3>跨仓联调命令配置（可选；留空则由外部环境回填实测证据）</h3>
            </div>
            {integrationAcs.map(({ ac, idx }) => (
              <div key={ac.id} className="integration-cmd-box form-stack" style={{ gap: 8 }}>
                <div className="inline-actions" style={{ gap: 8 }}>
                  <code className="mono">{ac.id}</code>
                  <strong>{ac.description}</strong>
                  <span className="muted" style={{ fontSize: 12 }}>
                    ({ac.repo_ids.join(" + ")})
                  </span>
                </div>
                {integrationPresets.length > 0 && (
                  <div className="chip-selector">
                    {integrationPresets.map((preset) => (
                      <button
                        key={preset.id}
                        type="button"
                        className="mini-chip"
                        aria-pressed={ac.command === preset.command}
                        onClick={() => updateIntegrationCommand(idx, preset.command)}
                        title={preset.command}
                      >
                        {preset.name}
                      </button>
                    ))}
                  </div>
                )}
                <input
                  className="mono"
                  placeholder="例如 pytest tests/e2e_refund.py（留空则支持外部录入证据）"
                  value={ac.command}
                  onChange={(event) => updateIntegrationCommand(idx, event.target.value)}
                />
              </div>
            ))}
          </div>
        )}

        {/* 4. Conversational PRD Revision Bar */}
        {editable && (
          <form
            className="form-stack"
            style={{ gap: 8, paddingTop: 10, borderTop: "1px solid var(--border)" }}
            onSubmit={submitRevision}
            onPaste={handleFeedbackPaste}
          >
            <div className="prd-feedback-bar" style={{ paddingTop: 0, borderTop: 0 }}>
              <input
                value={feedback}
                placeholder="对 PRD 有修改意见？直接告诉 AI 调整，或直接 Ctrl+V 粘贴截图…"
                disabled={Boolean(pending)}
                onChange={(event) => setFeedback(event.target.value)}
              />
              <button
                type="submit"
                className="secondary"
                disabled={Boolean(pending) || (!feedback.trim() && feedbackImages.length === 0)}
              >
                <IconRefresh size={13} />
                <span>{pending === "正在修订 PRD…" ? pending : "按意见修订 PRD"}</span>
              </button>
            </div>
            <ImageAttachmentBar
              images={feedbackImages}
              disabled={Boolean(pending)}
              label="附带修订截图"
              onAdd={(incoming) => setFeedbackImages((prev) => appendUniqueFiles(prev, incoming))}
              onRemove={(idx) => setFeedbackImages((prev) => prev.filter((_, i) => i !== idx))}
            />
          </form>
        )}
      </section>

      {/* 2. Unified Enterprise Standard PRD Document */}
      <section className="panel prd-document-panel" aria-label="企业标准多仓 PRD">
        <div className="prd-document-body">
          <MarkdownContent content={effectiveMarkdown} />
        </div>
      </section>

      {/* 2B. Stage 1 Technical Design (TD) Document */}
      {(hasTd || editable) && (
        <section className="panel form-stack" aria-label="技术设计文档 (TD)">
          <div className="section-heading">
            <div className="inline-actions">
              <h2>技术设计文档 (TD)</h2>
              {approved && hasTd ? (
                <span className="badge good">已随规格冻结</span>
              ) : hasTd ? (
                <span className="badge warning">待审阅确认</span>
              ) : (
                <span className="badge">尚未生成</span>
              )}
            </div>
            <div className="inline-actions">
              {hasTd && (
                <>
                  <button
                    type="button"
                    className="secondary compact"
                    onClick={() => void handleCopyTd()}
                  >
                    {copiedTd ? <IconCheck size={13} /> : <IconCopy size={13} />}
                    <span>{copiedTd ? "已复制" : "复制 TD"}</span>
                  </button>
                  <button
                    type="button"
                    className="secondary compact"
                    onClick={handleDownloadTd}
                  >
                    <IconFileText size={13} />
                    <span>下载 .md</span>
                  </button>
                </>
              )}
              {editable && hasTd && (
                <button
                  type="button"
                  className="secondary compact"
                  onClick={() => setEditingTd((prev) => !prev)}
                >
                  {editingTd ? "预览" : "编辑 TD"}
                </button>
              )}
              {editable && tdDirty && (
                <button
                  type="button"
                  className="secondary compact"
                  disabled={Boolean(pending)}
                  onClick={onSaveTd}
                >
                  {pending === "正在保存 TD…" ? pending : "保存 TD"}
                </button>
              )}
              {editable && !hasTd && (
                <button
                  type="button"
                  className="primary compact"
                  disabled={Boolean(pending) || unresolvedClarifications.length > 0}
                  onClick={() => void onGenerateTd()}
                >
                  {pending === "正在生成 TD…" ? pending : "生成技术设计 (TD)"}
                </button>
              )}
            </div>
          </div>

          {!hasTd ? (
            <p className="muted" style={{ margin: 0 }}>
              确认 PRD 澄清项后，点击「生成技术设计 (TD)」让 AI 基于所有参与仓库代码产出技术设计；审批冻结后 Stage 2 将全自动完成拆任务与编码。
            </p>
          ) : editingTd && editable ? (
            <textarea
              className="mono"
              rows={18}
              value={tdMarkdown}
              onChange={(event) => onChangeTd(event.target.value)}
            />
          ) : (
            <div className="prd-document-body">
              <MarkdownContent content={tdMarkdown} />
            </div>
          )}

          {editable && hasTd && (
            <form
              className="form-stack"
              style={{ gap: 8, paddingTop: 10, borderTop: "1px solid var(--border)" }}
              onSubmit={submitTdRevision}
              onPaste={handleTdFeedbackPaste}
            >
              <div className="prd-feedback-bar" style={{ paddingTop: 0, borderTop: 0 }}>
                <input
                  value={tdFeedback}
                  placeholder="对技术设计有修改意见？直接告诉 AI 调整，或直接 Ctrl+V 粘贴截图…"
                  disabled={Boolean(pending)}
                  onChange={(event) => setTdFeedback(event.target.value)}
                />
                <button
                  type="submit"
                  className="secondary"
                  disabled={Boolean(pending) || (!tdFeedback.trim() && tdFeedbackImages.length === 0)}
                >
                  <IconRefresh size={13} />
                  <span>{pending === "正在修订 TD…" ? pending : "按意见修订 TD"}</span>
                </button>
              </div>
              <ImageAttachmentBar
                images={tdFeedbackImages}
                disabled={Boolean(pending)}
                label="附带修订截图"
                onAdd={(incoming) => setTdFeedbackImages((prev) => appendUniqueFiles(prev, incoming))}
                onRemove={(idx) => setTdFeedbackImages((prev) => prev.filter((_, i) => i !== idx))}
              />
            </form>
          )}
        </section>
      )}

      {/* 3. Attached Screenshots & Original Raw Sources */}
      {(images.length > 0 || textSources.length > 0) && (
        <section className="panel form-stack" aria-label="附图与原始参考资料">
          {renderSourceAttachments(false)}
        </section>
      )}
    </div>
  );
}
