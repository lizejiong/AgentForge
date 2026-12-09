import { useEffect, useRef, useState, type ClipboardEvent } from "react";
import { api, ClarificationQuestion, RunSnapshot } from "../api/client";
import { IconAlert } from "../components/Icons";
import {
  ImageAttachmentBar,
  appendUniqueFiles,
  extractPastedImages,
} from "../components/ImageAttachmentBar";

interface Props {
  run: RunSnapshot;
  hasUnsavedDraft: boolean;
  onRefresh: () => void;
}

export function GatePanel({ run, hasUnsavedDraft, onRefresh }: Props) {
  const kind = String(run.pause_context.kind ?? "");
  const clarifying = kind === "clarify";
  const canReject =
    ["approve_prd", "approve_td", "approve_plan"].includes(kind) ||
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
          <h2 id="gate-heading">{clarifying ? "需要需求澄清" : "等待人工审批"}</h2>
        </div>
        <span className="badge warning">
          <span className="badge-dot" aria-hidden="true" />
          HITL 门禁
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
                    : "修订意见（打回时填写，支持直接 Ctrl+V 粘贴截图）"}
                </span>
                <input
                  value={feedback}
                  onChange={(event) => setFeedback(event.target.value)}
                  placeholder={
                    kind === "approve_final"
                      ? "例如：按截图调整按钮对齐/补充边界校验…"
                      : "若需要打回修订，请输入给执行器的修改说明，或直接粘贴截图…"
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
              {sending ? "正在提交…" : "批准并继续"}
            </button>
            {canReject && (
              <button
                type="button"
                className="secondary"
                disabled={sending || (!feedback.trim() && feedbackImages.length === 0)}
                onClick={() => action(() => api.reject(run.run_id, feedback, feedbackImages))}
              >
                {kind === "approve_final" ? "打回补充修改" : "打回修订"}
              </button>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
