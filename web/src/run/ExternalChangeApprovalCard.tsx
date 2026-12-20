import { useEffect, useState } from "react";
import type { RunSnapshot } from "../api/client";
import { externalApi, type CredentialInput, type ExternalRun } from "../api/external";
import { ExternalCredentialFields } from "../components/ExternalCredentialFields";

export function ExternalChangeApprovalCard({ run, onRefresh }: { run: RunSnapshot; onRefresh: () => void }) {
  const [data, setData] = useState<ExternalRun>();
  const [credentials, setCredentials] = useState<CredentialInput>({});
  const [feedback, setFeedback] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const digest = String(run.pause_context.approval_digest ?? "");
  const approval = run.pause_context.kind === "external_change_approval";

  useEffect(() => {
    let alive = true;
    setCredentials({});
    setFeedback("");
    setData(undefined);
    externalApi.run(run.run_id)
      .then((state) => { if (alive) setData(state); })
      .catch((cause: Error) => { if (alive) setError(cause.message); });
    return () => { alive = false; };
  }, [run.run_id, digest, run.pause_context.kind]);

  async function decide(action: "approve" | "reject" | "retry") {
    setPending(true);
    setError("");
    try {
      await externalApi.decide(run.run_id, action, digest, feedback, credentials);
      onRefresh();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setCredentials({});
      setPending(false);
    }
  }

  const plans = data?.plans.filter((row) => !["SUPERSEDED", "REJECTED"].includes(row.approval_status)) ?? [];
  return (
    <section className="panel form-stack">
      <h3>测试环境变更</h3>
      <p className="field-hint">{String(run.pause_context.message ?? "")}</p>
      {error && <p className="notice danger" role="alert">{error}</p>}
      {plans.map((row) => (
        <details key={row.plan_record_id} open>
          <summary>{row.resource_id} · {row.risk_level} · {row.approval_status}</summary>
          <p className="field-hint">
            {row.physical_target_key} · 远端 {row.expected_version} · 提交 {row.candidate_head_sha.slice(0, 12)}
          </p>
          <pre>{JSON.stringify(JSON.parse(row.diff_json), null, 2)}</pre>
          <pre>{JSON.stringify(JSON.parse(row.static_checks_json), null, 2)}</pre>
        </details>
      ))}
      {data?.observations.map((item) => (
        <p className="notice warning" key={item.resource_id}>
          {item.resource_id} · {item.summary} · {item.expected_version ?? "—"} → {item.observed_version ?? "待观测"}
        </p>
      ))}
      <ExternalCredentialFields
        inputs={data?.credential_inputs ?? {}}
        values={credentials} onChange={setCredentials} disabled={pending}
      />
      {approval && (
        <label className="field-label">
          <span>返工意见</span>
          <textarea value={feedback} onChange={(event) => setFeedback(event.target.value)} rows={2} />
        </label>
      )}
      <div className="inline-actions">
        {approval ? (
          <>
            <button type="button" className="primary" disabled={pending || !digest || !data} onClick={() => void decide("approve")}>批准并生效</button>
            <button type="button" className="secondary" disabled={pending || !feedback.trim()} onClick={() => void decide("reject")}>驳回返工</button>
          </>
        ) : (
          <button type="button" className="secondary" disabled={pending || !data} onClick={() => void decide("retry")}>重新核验</button>
        )}
        {pending && <span role="status">正在提交…</span>}
      </div>
    </section>
  );
}
