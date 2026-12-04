import React, { useCallback, useEffect, useState } from "react";
import { api, DoctorSnapshot, RunSnapshot } from "./api/client";
import { OverviewPage } from "./pages/OverviewPage";
import { PipelinePage } from "./pages/PipelinePage";
import { WorkbenchPage } from "./pages/WorkbenchPage";
import { ReviewPage } from "./pages/ReviewPage";
import { ReportPage } from "./pages/ReportPage";

type Tab = "overview" | "pipeline" | "workbench" | "review" | "report";

export const App: React.FC = () => {
  const [tab, setTab] = useState<Tab>("overview");
  const [doctor, setDoctor] = useState<DoctorSnapshot | null>(null);
  const [runs, setRuns] = useState<RunSnapshot[]>([]);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);

  const refresh = useCallback(() => {
    api.getDoctor().then(setDoctor).catch(() => {});
    api
      .listRuns()
      .then((res) => {
        setRuns(res.runs);
        if (!selectedRunId && res.runs.length > 0) {
          setSelectedRunId(res.runs[0].run_id);
        }
      })
      .catch(() => {});
  }, [selectedRunId]);

  useEffect(() => {
    refresh();
    const timer = setInterval(refresh, 3000);
    return () => clearInterval(timer);
  }, [refresh]);

  const activeRun = runs.find((r) => r.run_id === selectedRunId) ?? null;

  return (
    <div className="layout">
      <aside className="sidebar">
        <div className="brand">AgentForge</div>
        <button className={`nav-btn ${tab === "overview" ? "active" : ""}`} onClick={() => setTab("overview")}>
          1. 总览与发起
        </button>
        <button className={`nav-btn ${tab === "pipeline" ? "active" : ""}`} onClick={() => setTab("pipeline")}>
          2. 流水线与 DAG
        </button>
        <button className={`nav-btn ${tab === "workbench" ? "active" : ""}`} onClick={() => setTab("workbench")}>
          3. 澄清与审批
        </button>
        <button className={`nav-btn ${tab === "review" ? "active" : ""}`} onClick={() => setTab("review")}>
          4. Diff 与 Findings
        </button>
        <button className={`nav-btn ${tab === "report" ? "active" : ""}`} onClick={() => setTab("report")}>
          5. 准出报告与追溯
        </button>

        {activeRun && (
          <div style={{ marginTop: "auto", fontSize: 12, color: "var(--muted)" }}>
            当前 Run:<br />
            <strong style={{ color: "var(--text)" }}>{activeRun.run_slug}</strong><br />
            状态: {activeRun.status}
          </div>
        )}
      </aside>

      <main className="main">
        {tab === "overview" && (
          <OverviewPage
            doctor={doctor}
            runs={runs}
            onSelectRun={(id) => {
              setSelectedRunId(id);
              setTab("pipeline");
            }}
            onRefresh={refresh}
          />
        )}
        {tab === "pipeline" && <PipelinePage run={activeRun} onRefresh={refresh} />}
        {tab === "workbench" && <WorkbenchPage run={activeRun} onRefresh={refresh} />}
        {tab === "review" && <ReviewPage run={activeRun} onRefresh={refresh} />}
        {tab === "report" && <ReportPage run={activeRun} />}
      </main>
    </div>
  );
};
