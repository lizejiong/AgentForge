import { useEffect, useRef, useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { api, ArtifactResponse } from "../api/client";
import { CopyChip } from "../components/CopyChip";
import { IconCheck, IconCode, IconCopy, IconFileText } from "../components/Icons";

interface Props {
  runId: string;
  path: string;
  title: string;
  revision: string;
  draft: string | undefined;
  onEdit: (content: string | undefined) => void;
  onSaved: (content: string) => void;
}

export function ArtifactDocument({ runId, path, title, revision, draft, onEdit, onSaved }: Props) {
  const [artifact, setArtifact] = useState<ArtifactResponse | null>(null);
  const [readError, setReadError] = useState("");
  const [sourceMode, setSourceMode] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveMessage, setSaveMessage] = useState("");
  const [saveError, setSaveError] = useState("");
  const [copied, setCopied] = useState(false);
  const saveVersion = useRef(0);
  const markdown = path.endsWith(".md");

  useEffect(() => {
    const controller = new AbortController();
    const version = saveVersion.current;
    setReadError("");
    api
      .getArtifact(runId, path, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted && saveVersion.current === version) setArtifact(value);
      })
      .catch((cause: Error) => {
        if (!controller.signal.aborted && saveVersion.current === version) setReadError(cause.message);
      });
    return () => controller.abort();
  }, [runId, path, revision]);

  const save = async () => {
    if (draft === undefined || !artifact?.editable || saving) return;
    setSaving(true);
    setSaveError("");
    setSaveMessage("");
    saveVersion.current += 1;
    try {
      const saved = await api.putArtifact(runId, path, draft);
      saveVersion.current += 1;
      setArtifact(saved);
      onSaved(draft);
      setSaveMessage(saved.validation_errors.length ? "草稿已保存，有待修正的校验项。" : "草稿已保存。");
    } catch (cause) {
      setSaveError((cause as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const content = draft ?? artifact?.content ?? "";

  const copyContent = async () => {
    if (!content) return;
    try {
      await navigator.clipboard.writeText(content);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      // Ignore clipboard failure.
    }
  };

  return (
    <section className="artifact-preview" aria-label={title}>
      <div className="artifact-doc-header">
        <div className="artifact-doc-title">
          <h3>{title}</h3>
          <CopyChip text={path} label={`复制路径 ${path}`} />
          {artifact?.editable && (
            <span className="badge warning">
              <span className="badge-dot" aria-hidden="true" />
              {draft === undefined ? "可编辑草稿" : "有未保存修改"}
            </span>
          )}
        </div>
        <div className="inline-actions">
          {artifact && content && (
            <button type="button" className="secondary compact" onClick={copyContent}>
              {copied ? <IconCheck size={13} /> : <IconCopy size={13} />}
              <span>{copied ? "已复制" : "复制内容"}</span>
            </button>
          )}
          {markdown && artifact && (
            <button
              type="button"
              className="secondary compact"
              aria-pressed={sourceMode}
              onClick={() => setSourceMode((value) => !value)}
            >
              {sourceMode ? <IconFileText size={13} /> : <IconCode size={13} />}
              <span>{sourceMode ? "阅读视图" : artifact.editable ? "编辑源码" : "查看源码"}</span>
            </button>
          )}
          {artifact?.editable && draft !== undefined && (
            <button type="button" className="primary compact" disabled={saving} onClick={save}>
              {saving ? "正在保存…" : "保存草稿"}
            </button>
          )}
        </div>
      </div>

      {readError && (
        <p className="notice warning" role="status">
          {readError}
        </p>
      )}
      {saveError && (
        <p className="notice danger" role="alert">
          {saveError}
        </p>
      )}
      {saveMessage && (
        <p className="notice good" role="status">
          {saveMessage}
        </p>
      )}
      {!!artifact?.validation_errors.length && (
        <ul className="notice danger">
          {artifact.validation_errors.map((message, index) => (
            <li key={index}>{message}</li>
          ))}
        </ul>
      )}
      {!artifact && !readError && <p className="empty-state">正在读取产物…</p>}
      {artifact &&
        (markdown && !sourceMode ? (
          <div className="markdown">
            <Markdown
              skipHtml
              remarkPlugins={[remarkGfm]}
              disallowedElements={["img"]}
              components={{
                table: ({ children }) => (
                  <div className="table-wrap">
                    <table>{children}</table>
                  </div>
                ),
                a: ({ children, href }) => (
                  <a href={href} target="_blank" rel="noreferrer">
                    {children}
                  </a>
                ),
              }}
            >
              {content}
            </Markdown>
          </div>
        ) : artifact.editable ? (
          <textarea
            rows={16}
            className="artifact-editor"
            aria-label={title + "源码"}
            value={content}
            onChange={(event) => {
              const value = event.target.value;
              onEdit(value === artifact.content ? undefined : value);
            }}
          />
        ) : (
          <pre className="code artifact-code">{content || "产物为空"}</pre>
        ))}
    </section>
  );
}
