import React, { useEffect, useState } from "react";
import { api, ArtifactResponse, ClarificationQuestion, RunSnapshot } from "../api/client";

interface Props {
  run: RunSnapshot | null;
  onRefresh: () => void;
}

export const WorkbenchPage: React.FC<Props> = ({ run, onRefresh }) => {
  const [selectedPath, setSelectedPath] = useState<string>("");
  const [artifact, setArtifact] = useState<ArtifactResponse | null>(null);
  const [draftContent, setDraftContent] = useState("");
  const [feedback, setFeedback] = useState("");
  const [msg, setMsg] = useState<string | null>(null);
  const [valErrors, setValErrors] = useState<string[]>([]);

  // Clarify state
  const [questions, setQuestions] = useState<ClarificationQuestion[]>([]);
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [rationales, setRationales] = useState<Record<string, string>>({});
  const [submittingClarify, setSubmittingClarify] = useState(false);

  const isClarifyGate = run?.status === "PAUSED_HITL" && run?.pause_context?.kind === "clarify";
  const draftPaths = ((run?.pause_context?.draft_paths as string[]) ?? []).map((p) =>
    p.replace(/^\.agentforge\/runs\/[^/]+\//, "")
  );

  useEffect(() => {
    if (!run) return;
    const initial = draftPaths[0] || run.artifacts_list[0] || "";
    setSelectedPath(initial);

    if (isClarifyGate) {
      api
        .getQuestions(run.run_id)
        .then((res) => {
          setQuestions(res.questions);
          const defaults: Record<string, string> = {};
          for (const q of res.questions) {
            defaults[q.id] = q.recommended_option || q.options[0]?.key || "";
          }
          setAnswers(defaults);
        })
        .catch(() => setQuestions([]));
    }
  }, [run?.run_id, run?.status, isClarifyGate]);

  useEffect(() => {
    if (!run || !selectedPath) return;
    api
      .getArtifact(run.run_id, selectedPath)
      .then((res) => {
        setArtifact(res);
        setDraftContent(res.content);
        setValErrors(res.validation_errors);
      })
      .catch((e) => setMsg(String(e)));
  }, [run?.run_id, selectedPath]);

  if (!run) return <div className="card">请先选择一个 Run。</div>;

  const handleSubmitClarify = async () => {
    setSubmittingClarify(true);
    setMsg(null);
    try {
      const payload = questions.map((q) => ({
        question_id: q.id,
        selected_option: answers[q.id] || q.recommended_option || "",
        rationale: rationales[q.id] || "",
      }));
      await api.submitClarify(run.run_id, payload);
      setMsg("澄清决策已提交，流水线正在继续执行");
      onRefresh();
    } catch (e) {
      setMsg(String(e));
    } finally {
      setSubmittingClarify(false);
    }
  };

  const handleSaveDraft = async () => {
    if (!selectedPath) return;
    try {
      const res = await api.putArtifact(run.run_id, selectedPath, draftContent);
      setArtifact(res);
      setValErrors(res.validation_errors);
      setMsg(res.validation_errors.length === 0 ? "草稿已保存且校验通过" : "草稿已保存，但存在校验错误");
    } catch (e) {
      setMsg(String(e));
    }
  };

  const handleApprove = async () => {
    try {
      await api.approve(run.run_id);
      setMsg("已批准并继续流转");
      onRefresh();
    } catch (e) {
      setMsg(String(e));
    }
  };

  const handleReject = async () => {
    try {
      await api.reject(run.run_id, feedback);
      setMsg("已附批注打回修订");
      setFeedback("");
      onRefresh();
    } catch (e) {
      setMsg(String(e));
    }
  };

  return (
    <div>
      <h1>澄清与审批工作台（Workbench）</h1>
      {msg && <div className="alert">{msg}</div>}
      {valErrors.length > 0 && (
        <div className="alert err">
          <strong>校验错误（批准离开门禁前必须修复）：</strong>
          <ul>
            {valErrors.map((e, i) => (
              <li key={i}>{e}</li>
            ))}
          </ul>
        </div>
      )}

      {isClarifyGate && questions.length > 0 && (
        <div className="card">
          <h3>需求澄清问答（已默认高亮推荐项）</h3>
          {questions.map((q) => (
            <div key={q.id} style={{ marginBottom: 16 }}>
              <div className="row" style={{ marginBottom: 8 }}>
                <strong>
                  [{q.id}] {q.question}
                </strong>
                {q.blocker && <span className="badge err">阻断项 Blocker</span>}
              </div>
              {q.options.length > 0 ? (
                <div>
                  {q.options.map((opt) => {
                    const isRec = opt.key === q.recommended_option;
                    const isSel = answers[q.id] === opt.key;
                    return (
                      <div
                        key={opt.key}
                        className={`option-card ${isSel ? "selected" : ""} ${isRec ? "recommended" : ""}`}
                        onClick={() => setAnswers((prev) => ({ ...prev, [q.id]: opt.key }))}
                      >
                        <div className="row" style={{ justifyContent: "space-between" }}>
                          <span>
                            <strong>{opt.key}. {opt.label}</strong>
                          </span>
                          {isRec && <span className="badge ok">推荐选项</span>}
                        </div>
                        {opt.description && (
                          <div style={{ fontSize: 12, color: "var(--muted)", marginTop: 4 }}>{opt.description}</div>
                        )}
                      </div>
                    );
                  })}
                </div>
              ) : (
                <input
                  value={answers[q.id] ?? ""}
                  onChange={(e) => setAnswers((prev) => ({ ...prev, [q.id]: e.target.value }))}
                  placeholder="请输入决策结论..."
                />
              )}
              <input
                value={rationales[q.id] ?? ""}
                onChange={(e) => setRationales((prev) => ({ ...prev, [q.id]: e.target.value }))}
                placeholder="可选：补充决策说明..."
                style={{ marginTop: 6, fontSize: 12 }}
              />
            </div>
          ))}
          <button className="primary" onClick={handleSubmitClarify} disabled={submittingClarify}>
            {submittingClarify ? "提交中..." : "提交澄清决策并继续"}
          </button>
        </div>
      )}

      <div className="card">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <div className="row">
            <label>查看/编辑产物：</label>
            <select
              style={{ width: 280 }}
              value={selectedPath}
              onChange={(e) => setSelectedPath(e.target.value)}
            >
              {run.artifacts_list.map((p) => (
                <option key={p} value={p}>
                  {p} {draftPaths.includes(p) ? "(待审批草稿)" : ""}
                </option>
              ))}
            </select>
          </div>
          {run.status === "PAUSED_HITL" && !isClarifyGate && (
            <div className="row">
              {artifact?.editable && (
                <button className="secondary" onClick={handleSaveDraft}>保存草稿并校验</button>
              )}
              <button className="primary" onClick={handleApprove}>一键批准</button>
            </div>
          )}
        </div>
      </div>

      <div className="grid-2">
        <div className="card">
          <h3>源码编辑 {artifact?.editable ? "(可编辑草稿)" : "(只读)"}</h3>
          <textarea
            rows={22}
            value={draftContent}
            readOnly={!artifact?.editable}
            onChange={(e) => setDraftContent(e.target.value)}
            style={{ fontFamily: "monospace", fontSize: 12 }}
          />
        </div>
        <div className="card">
          <h3>实时预览</h3>
          <pre className="code" style={{ maxHeight: 460, overflowY: "auto" }}>
            {draftContent || "（空）"}
          </pre>
        </div>
      </div>

      {run.status === "PAUSED_HITL" && !isClarifyGate && (
        <div className="card">
          <h3>打回并附修订批注</h3>
          <div className="row">
            <input
              value={feedback}
              onChange={(e) => setFeedback(e.target.value)}
              placeholder="输入修订建议..."
              style={{ flex: 1 }}
            />
            <button className="danger" onClick={handleReject}>打回修订</button>
          </div>
        </div>
      )}
    </div>
  );
};
