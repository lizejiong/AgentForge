import { useEffect, useState } from "react";
import { externalApi, type CredentialInput, type ProductionState } from "../api/external";
import { ExternalCredentialFields } from "../components/ExternalCredentialFields";

export function ProdTicketsPanel({ id, status }: { id: string; status: string }) {
  const [data, setData] = useState<ProductionState>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [values, setValues] = useState<CredentialInput>({});

  useEffect(() => {
    let active = true;
    externalApi.prod(id).then((current) => { if (active) setData(current); })
      .catch((cause: Error) => { if (active) setError(cause.message); });
    return () => { active = false; };
  }, [id, status]);

  async function act(action: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await action();
      setData(await externalApi.prod(id));
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusy(false);
      setValues({});
    }
  }

  if (!data?.configured && !error) return null;
  return (
    <section className="panel form-stack">
      <div className="section-heading">
        <h3>生产工单</h3>
        <button type="button" className="secondary compact" disabled={busy} onClick={() => void act(() => externalApi.prodPlan(id, values))}>
          {busy ? "正在处理…" : "预演并刷新资格"}
        </button>
      </div>
      {error && <p className="notice danger" role="alert">{error}</p>}
      {data?.issues.map((issue) => <p className="field-hint" key={issue}>{issue}</p>)}
      <ExternalCredentialFields inputs={data?.credential_inputs ?? {}} values={values} onChange={setValues} disabled={busy} />
      {data?.plans.filter((row) => row.status !== "SUPERSEDED").map((row) => (
        <details key={row.prod_change_id} open>
          <summary>{row.resource_id} · {row.status} · 远端 {row.expected_version}</summary>
          {row.ticket_url && <a href={row.ticket_url} target="_blank" rel="noreferrer">{row.ticket_id} · {row.ticket_status}</a>}
          <pre>{JSON.stringify(JSON.parse(row.diff_json), null, 2)}</pre>
          {row.status === "PREVIEW" && (
            <button type="button" className="primary compact" disabled={busy || !data.eligible} onClick={() => void act(() => externalApi.prodSubmit(id, row, values))}>
              批准并提交工单
            </button>
          )}
        </details>
      ))}
      {data?.previous_tickets.map((row) => (
        <div key={row.prod_change_id} className="inline-actions">
          <span>v{row.revision} · {row.resource_id}</span>
          {row.ticket_url && <a href={row.ticket_url} target="_blank" rel="noreferrer">{row.ticket_id}</a>}
          {row.ticket_id && (
            <label className="field-label">
              <span>修订处置</span>
              <select disabled={busy} value={row.revise_disposition ?? ""} onChange={(event) => {
                const disposition = event.target.value;
                if (disposition) void act(() => externalApi.disposition(id, row, disposition));
              }}>
                <option value="">请选择</option>
                <option value="keep">保留工单</option>
                <option value="cancel_requested">已申请撤销</option>
                <option value="incremental_needed">另提增量单</option>
              </select>
            </label>
          )}
        </div>
      ))}
    </section>
  );
}
