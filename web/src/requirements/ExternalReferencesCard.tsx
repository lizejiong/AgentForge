import { useState } from "react";
import { externalApi, parseDocRefs } from "../api/external";
import type { RequirementRecord, RequirementStatus } from "../api/requirements";

export function ExternalReferencesCard({ record, onSaved }: {
  record: RequirementRecord;
  onSaved: (result: RequirementStatus) => void;
}) {
  const [links, setLinks] = useState(
    (record.external_doc_refs ?? []).map((ref) => [ref.resource_id, ref.doc_url ?? ref.doc_id].filter(Boolean).join(" ")).join("\n"),
  );
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const observed = record.plan?.external_references ?? [];
  if (record.approved_at && !observed.length) return null;

  async function save() {
    setBusy(true);
    setError("");
    try {
      onSaved(await externalApi.saveLinks(record.requirement_id, parseDocRefs(links)));
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="panel form-stack">
      <h3>外部参考资料</h3>
      {error && <p className="notice danger" role="alert">{error}</p>}
      {!record.approved_at && (
        <>
          <label className="field-label">
            <span>文档链接或文档 ID</span>
            <textarea rows={2} value={links} onChange={(event) => setLinks(event.target.value)} />
            <span className="field-hint">每行一条。绑定多个资源时，在链接前加资源标识与空格。</span>
          </label>
          <div><button type="button" className="secondary compact" disabled={busy} onClick={() => void save()}>
            {busy ? "正在保存…" : "保存参考资料"}
          </button></div>
        </>
      )}
      {observed.map((ref) => (
        <div className="inline-actions" key={ref.resource_id + ":" + ref.doc_id}>
          <strong>{ref.title || ref.doc_id}</strong>
          <span className="field-hint">{ref.resource_id} · {ref.doc_version}{ref.stale ? " · 已过期" : ""}</span>
          <span className="field-hint">{ref.verification_status === "unverified" ? "仅供参考" : ref.verification_status}</span>
          {ref.verified_against && <code>{ref.verified_against}</code>}
        </div>
      ))}
    </section>
  );
}
