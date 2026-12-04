import React, { useEffect, useState } from "react";
import { api, ArtifactResponse, RunSnapshot } from "../api/client";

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

  const draftPaths = ((run?.pause_context?.draft_paths as string[]) ?? []).map((p) =>
    p.replace(/^\.agentforge\/runs\/[^/]+\//, "")
  );

  useEffect(() => {
    if (!run) return;
    const initial = draftPaths[0] || run.artifacts_list[0] || "";
    setSelectedPath(initial);
  }, [run?.run_id, run?.status]);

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
          {run.status === "PAUSED_HITL" && (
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

      {run.status === "PAUSED_HITL" && (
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
