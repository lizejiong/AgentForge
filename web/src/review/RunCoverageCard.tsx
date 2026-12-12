import { useEffect, useState } from "react";
import { apiFetch } from "../api/client";

type CoverageResponse = {
  requirement_id: string | null;
  latest_review: {
    id: string;
    state: "running" | "completed" | "failed";
    conclusion?: string | null;
    repo_finding?: string | null;
    suggestion_ids: string[];
  } | null;
};

export function RunCoverageCard({
  runId,
  requirementId,
}: {
  runId: string;
  requirementId: string;
}) {
  const [coverage, setCoverage] = useState<CoverageResponse>();
  const [error, setError] = useState("");

  useEffect(() => {
    const abort = new AbortController();
    apiFetch<CoverageResponse>(
      "/api/runs/" + encodeURIComponent(runId) + "/review-coverage",
      { signal: abort.signal },
    )
      .then(setCoverage)
      .catch((cause: Error) => {
        if (!abort.signal.aborted) setError(cause.message);
      });
    return () => abort.abort();
  }, [runId]);

  const latest = coverage?.latest_review;
  const targetUrl = "/?requirement=" + encodeURIComponent(requirementId);

  return (
    <section className="panel artifact-preview run-review" aria-label="需求复盘覆盖">
      <div className="section-heading">
        <h3>需求复盘</h3>
        <a className="secondary compact" href={targetUrl}>
          前往需求页复盘
        </a>
      </div>
      <p className="muted">
        该运行属于需求 <code>{requirementId}</code>，复盘统一在需求页进行。
      </p>
      {error && <p role="alert" className="notice danger">{error}</p>}
      {latest ? (
        <div className="finding-card">
          <p>
            <strong>
              {latest.repo_finding || latest.conclusion || (latest.state === "running" ? "需求复盘正在执行…" : "已完成需求复盘")}
            </strong>
          </p>
          <p className="muted">
            涉及本仓的建议：{latest.suggestion_ids.length} 条
          </p>
        </div>
      ) : (
        <p className="muted">该需求暂未发起复盘，可在所有仓库停止后前往需求页发起评测。</p>
      )}
    </section>
  );
}
