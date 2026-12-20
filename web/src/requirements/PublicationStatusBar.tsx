import { useEffect, useState } from "react";
import { externalApi, type Publication } from "../api/external";
import { MarkdownContent } from "../components/MarkdownContent";

export function PublicationStatusBar({ id, revision }: { id: string; revision: string }) {
  const [rows, setRows] = useState<Publication[]>([]);
  const [pending, setPending] = useState("");
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    const refresh = () => externalApi.publications(id)
      .then((items) => { if (active) { setRows(items); setError(""); } })
      .catch((cause: Error) => { if (active) setError(cause.message); });
    void refresh();
    const timer = window.setInterval(() => void refresh(), 6000);
    return () => { active = false; window.clearInterval(timer); };
  }, [id, revision]);

  async function retry(pub: string) {
    setPending(pub);
    setError("");
    try {
      setRows(await externalApi.retryPublication(id, pub));
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setPending("");
    }
  }

  const latest = rows.filter((item, index) => rows.findIndex((row) => row.destination_id === item.destination_id) === index);
  if (!latest.length && !error) return null;
  return (
    <section className="panel form-stack">
      <h3>知识库同步</h3>
      {error && <p className="notice danger" role="alert">{error}</p>}
      {latest.map((row) => (
        <div className="form-stack" key={row.pub_id}>
          <div className="inline-actions">
            <strong>{row.destination_id}</strong>
            <span className="field-hint">v{row.pub_version} · {row.status}</span>
            {row.external_url && <a href={row.external_url} target="_blank" rel="noreferrer">查看文档</a>}
            {["FAILED", "BLOCKED_POLICY"].includes(row.status) && (
              <button type="button" className="secondary compact" disabled={Boolean(pending)} onClick={() => void retry(row.pub_id)}>
                {pending === row.pub_id ? "正在同步…" : "重新同步"}
              </button>
            )}
          </div>
          {row.last_error && <p className="field-hint">{row.last_error}</p>}
          {row.payload_markdown && (
            <details><summary>发布预览</summary><MarkdownContent content={row.payload_markdown} /></details>
          )}
        </div>
      ))}
    </section>
  );
}
