import { useEffect, useRef, useState, type ClipboardEvent } from "react";
import { api, ClarificationQuestion, RunSnapshot } from "../api/client";
import { IconAlert } from "../components/Icons";
import {
  ImageAttachmentBar,
  appendUniqueFiles,
  extractPastedImages,
} from "../components/ImageAttachmentBar";

import { ExternalChangeApprovalCard } from "./ExternalChangeApprovalCard";

interface Props {
  run: RunSnapshot;
  hasUnsavedDraft: boolean;
  onRefresh: () => void;
}

export function GatePanel({ run, hasUnsavedDraft, onRefresh }: Props) {
  const kind = String(run.pause_context.kind ?? "");
  return kind.startsWith("external_")
    ? <ExternalChangeApprovalCard run={run} onRefresh={onRefresh} />
    : <StandardGatePanel run={run} hasUnsavedDraft={hasUnsavedDraft} onRefresh={onRefresh} />;
}

function StandardGatePanel({ run, hasUnsavedDraft, onRefresh }: Props) {
  const kind = String(run.pause_context.kind ?? "");
  const clarifying = kind === "clarify";
  const confirmingDiffGate = kind === "confirm_diff_gate";
  const canReject =
    confirmingDiffGate ||
    (kind === "approve_final" && run.entry_mode !== "verify");
  const [questions, setQuestions] = useState<ClarificationQuestion[] | null>(null);
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [rationales, setRationales] = useState<Record<string, string>>({});
  const [feedback, setFeedback] = useState("");
  const [feedbackImages, setFeedbackImages] = useState<File[]>([]);
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  const pasteSeqRef = useRef(1);

  useEffect(() => {
    setFeedback("");
    setFeedbackImages([]);
    setError("");
  }, [run.run_id, kind]);

  useEffect(() => {
    if (!clarifying) return;
    const abort = new AbortController();
    api
      .getQuestions(run.run_id, abort.signal)
      .then((data) => {
        if (abort.signal.aborted) return;
        setQuestions(data.questions);
        setAnswers(
          Object.fromEntries(
            data.questions.map((question) => [
              question.id,
              question.recommended_option || question.options[0]?.key || "",
            ]),
          ),
        );
      })
      .catch((cause: Error) => {
        if (!abort.signal.aborted) setError(cause.message);
      });
    return () => abort.abort();
  }, [run.run_id, clarifying]);

  const handlePaste = (event: ClipboardEvent) => {
    if (sending || (!clarifying && !canReject)) return;
    const pasted = extractPastedImages(event, () => pasteSeqRef.current++, "审批截图");
    if (pasted.length > 0) {
      setFeedbackImages((prev) => appendUniqueFiles(prev, pasted));
    }
  };

  const action = async (operation: () => Promise<unknown>) => {
    if (sending) return;
    setSending(true);
    setError("");
    try {
      await operation();
      setFeedback("");
      setFeedbackImages([]);
      onRefresh();
    } catch (cause) {
      setError((cause as Error).message);
      setSending(false);
    }
  };

  const submit = () => {
    if (!questions) return;
    return action(() =>
      api.submitClarify(
        run.run_id,
        questions.map((question) => ({
          question_id: question.id,
          selected_option: answers[question.id] ?? "",
          rationale: rationales[question.id] ?? "",
        })),
        feedbackImages,
      ),
    );
  };

  return (
    <section
      className="panel gate-panel"
      id="run-gate"
      aria-labelledby="gate-heading"
      onPaste={handlePaste}
    >
      <div className="gate-header">
        <div className="gate-title">
          <IconAlert size={18} />
          <h2 id="gate-heading">
            {clarifying
              ? "需要需求澄清"
              : confirmingDiffGate
                ? "检测到测试防退化告警 · 需要人工确认"
                : "等待人工审批"}
          </h2>
        </div>
        <span className="badge warning">
          <span className="badge-dot" aria-hidden="true" />
          人工确认
        </span>
      </div>

      {error && (
        <p role="alert" className="notice danger">
          {error}
        </p>
      )}

      {clarifying ? (
        <div className="form-stack">
          {!questions && !error && <p className="muted">正在读取澄清问题…</p>}
          {questions?.map((question) => (
            <fieldset key={question.id}>
              <legend>
                {question.question}
                {question.blocker && <span className="badge warning">必答</span>}
              </legend>
              {question.options.map((option) => (
                <label key={option.key} className="choice-row">
                  <input
                    type="radio"
                    name={question.id}
                    value={option.key}
                    checked={answers[question.id] === option.key}
                    onChange={() => setAnswers((current) => ({ ...current, [question.id]: option.key }))}
                  />
                  <span>
                    <strong>{option.label}</strong>
                    {option.key === question.recommended_option && <small> · 推荐</small>}
                    {option.description && <small className="choice-description">{option.description}</small>}
                  </span>
                </label>
              ))}
              {!question.options.length && (
                <input
                  aria-label="澄清答复"
                  value={answers[question.id] ?? ""}
                  onChange={(event) => setAnswers((current) => ({ ...current, [question.id]: event.target.value }))}
                />
              )}
              <input
                aria-label="补充说明"
                placeholder="补充说明（可选，支持直接 Ctrl+V 粘贴参考截图）"
                value={rationales[question.id] ?? ""}
                onChange={(event) => setRationales((current) => ({ ...current, [question.id]: event.target.value }))}
              />
            </fieldset>
          ))}
          {questions && (
            <>
              <ImageAttachmentBar
                images={feedbackImages}
                disabled={sending}
                label="附带澄清截图"
                onAdd={(incoming) => setFeedbackImages((prev) => appendUniqueFiles(prev, incoming))}
                onRemove={(idx) => setFeedbackImages((prev) => prev.filter((_, i) => i !== idx))}
              />
              <div>
                <button type="button" className="primary" disabled={sending} onClick={submit}>
                  {sending ? "正在提交…" : "提交澄清并继续"}
                </button>
              </div>
            </>
          )}
        </div>
      ) : (
        <div className="form-stack">
          {hasUnsavedDraft && <p className="notice warning">请先保存待审批产物中的修改，再执行批准操作。</p>}
          {canReject && (
            <>
              <label className="field-label">
                <span>
                  {kind === "approve_final"
                    ? "打回修改意见（若不通过，填写修改说明或直接 Ctrl+V 贴图后将增量回退至实现阶段）"
                    : "补充修复意见（可选，打回后 AI 将自动恢复原有测试并修正告警）"}
                </span>
                <input
                  value={feedback}
                  onChange={(event) => setFeedback(event.target.value)}
                  placeholder={
                    kind === "approve_final"
                      ? "例如：按截图调整按钮对齐/补充边界校验…"
                      : "可选：补充需要 AI 注意的测试恢复说明…"
                  }
                />
              </label>
              <ImageAttachmentBar
                images={feedbackImages}
                disabled={sending}
                label="附带审阅截图"
                onAdd={(incoming) => setFeedbackImages((prev) => appendUniqueFiles(prev, incoming))}
                onRemove={(idx) => setFeedbackImages((prev) => prev.filter((_, i) => i !== idx))}
              />
            </>
          )}
          <div className="inline-actions">
            <button
              type="button"
              className="primary"
              disabled={sending || hasUnsavedDraft}
              onClick={() => action(() => api.approve(run.run_id))}
            >
              {sending
                ? "正在提交…"
                : confirmingDiffGate
                  ? "确认合理，放行并继续"
                  : "批准并继续"}
            </button>
            {canReject && (
              <button
                type="button"
                className="secondary"
                disabled={
                  sending ||
                  (!confirmingDiffGate && !feedback.trim() && feedbackImages.length === 0)
                }
                onClick={() => action(() => api.reject(run.run_id, feedback, feedbackImages))}
              >
                {kind === "approve_final" ? "打回补充修改" : "打回 AI 恢复测试"}
              </button>
            )}
          </div>
        </div>
      )}
    </section>
  );
}

export function Stage3EscalatedPanel({
  run,
  onRefresh,
}: {
  run: RunSnapshot;
  onRefresh: () => void;
}) {
  const [feedback, setFeedback] = useState("");
  const [feedbackImages, setFeedbackImages] = useState<File[]>([]);
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  const pasteSeqRef = useRef(1);

  const blockingReasons = Array.isArray(run.pause_context.blocking_reasons)
    ? run.pause_context.blocking_reasons.filter(
        (item): item is string => typeof item === "string" && item.trim().length > 0,
      )
    : [];
  const summaryMessage =
    typeof run.pause_context.message === "string" ? run.pause_context.message : "";

  const handlePaste = (event: ClipboardEvent) => {
    if (sending) return;
    const pasted = extractPastedImages(event, () => pasteSeqRef.current++, "修复说明截图");
    if (pasted.length > 0) {
      setFeedbackImages((prev) => appendUniqueFiles(prev, pasted));
    }
  };

  const sendBack = async () => {
    if (sending) return;
    setSending(true);
    setError("");
    try {
      await api.reject(run.run_id, feedback, feedbackImages);
      setFeedback("");
      setFeedbackImages([]);
      onRefresh();
    } catch (cause) {
      setError((cause as Error).message);
      setSending(false);
    }
  };

  return (
    <section
      className="panel gate-panel"
      id="run-stage3-escalated"
      aria-labelledby="stage3-escalated-heading"
      onPaste={handlePaste}
    >
      <div className="gate-header">
        <div className="gate-title">
          <IconAlert size={18} />
          <h2 id="stage3-escalated-heading">验收未通过 · 可一键打回实现阶段修复</h2>
        </div>
        <span className="badge danger">
          <span className="badge-dot" aria-hidden="true" />
          待处理
        </span>
      </div>

      {error && (
        <p role="alert" className="notice danger">
          {error}
        </p>
      )}

      {blockingReasons.length > 0 ? (
        <div className="notice danger form-stack" role="status" style={{ margin: 0 }}>
          <strong>本轮未通过项（打回时将自动带入修复指令）：</strong>
          <ul style={{ margin: 0, paddingLeft: 18 }}>
            {blockingReasons.map((reason, idx) => (
              <li key={idx}>{reason}</li>
            ))}
          </ul>
        </div>
      ) : (
        summaryMessage && (
          <p className="notice warning" role="status" style={{ margin: 0 }}>
            {summaryMessage}
          </p>
        )
      )}

      <div className="form-stack">
        <label className="field-label">
          <span>补充修复意见（可选，支持直接 Ctrl+V 粘贴截图；不填也会自动带上上述未通过原因）</span>
          <input
            value={feedback}
            onChange={(event) => setFeedback(event.target.value)}
            placeholder="例如：顺便检查边界条件或按截图调整展示…"
          />
        </label>
        <ImageAttachmentBar
          images={feedbackImages}
          disabled={sending}
          label="附带参考截图"
          onAdd={(incoming) => setFeedbackImages((prev) => appendUniqueFiles(prev, incoming))}
          onRemove={(idx) => setFeedbackImages((prev) => prev.filter((_, i) => i !== idx))}
        />
        <div className="inline-actions">
          <button
            type="button"
            className="primary"
            disabled={sending}
            onClick={() => void sendBack()}
          >
            {sending ? "正在打回修复…" : "带未通过原因打回实现修复"}
          </button>
          <button
            type="button"
            className="secondary"
            disabled={sending}
            onClick={async () => {
              setSending(true);
              setError("");
              try {
                await api.resume(run.run_id);
                onRefresh();
              } catch (cause) {
                setError((cause as Error).message);
                setSending(false);
              }
            }}
          >
            仅重试当前步骤（已手工改代码时用）
          </button>
        </div>
      </div>
    </section>
  );
}
