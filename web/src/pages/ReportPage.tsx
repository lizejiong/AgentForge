import React, { useEffect, useState } from "react";
import { api, RunSnapshot } from "../api/client";

interface Props {
  run: RunSnapshot | null;
}

export const ReportPage: React.FC<Props> = ({ run }) => {
  const [summaryMd, setSummaryMd] = useState("");
  const [acceptanceMd, setAcceptanceMd] = useState("");
  const [testReportMd, setTestReportMd] = useState("");

  useEffect(() => {
    if (!run) return;
    api.getArtifact(run.run_id, "verify/delivery-summary.md").then((a) => setSummaryMd(a.content)).catch(() => setSummaryMd(""));
    api.getArtifact(run.run_id, "verify/acceptance-report.md").then((a) => setAcceptanceMd(a.content)).catch(() => setAcceptanceMd(""));
    api.getArtifact(run.run_id, "verify/test-report.md").then((a) => setTestReportMd(a.content)).catch(() => setTestReportMd(""));
  }, [run?.run_id, run?.updated_at]);

  if (!run) return <div className="card">请先选择一个 Run。</div>;

  return (
    <div>
      <h1>准出报告与追溯（Report）</h1>

      <div className="card">
        <div className="row" style={{ marginBottom: 8 }}>
          <span className="badge info">送验提交: {run.submitted_commit_sha?.slice(0, 8) ?? "-"}</span>
          <span className="badge info">最终受验提交: {run.verified_commit_sha?.slice(0, 8) ?? "-"}</span>
          {run.report_valid !== null && (
            <span className={`badge ${run.report_valid ? "ok" : "err"}`}>
              报告状态: {run.report_valid ? "有效 (valid)" : `已过期 (${run.report_validity_detail})`}
            </span>
          )}
        </div>
        <h3>交付摘要（含两行首页：本次检查 / 本次结果）</h3>
        <pre className="code">{summaryMd || "尚未生成 delivery-summary.md"}</pre>
      </div>

      <div className="grid-2">
        <div className="card">
          <h3>准出报告与 AC 追溯明细</h3>
          <pre className="code" style={{ maxHeight: 420, overflowY: "auto" }}>
            {acceptanceMd || "尚未生成 acceptance-report.md"}
          </pre>
        </div>
        <div className="card">
          <h3>自包含最小测试证据</h3>
          <pre className="code" style={{ maxHeight: 420, overflowY: "auto" }}>
            {testReportMd || "尚未生成 test-report.md"}
          </pre>
        </div>
      </div>
    </div>
  );
};
