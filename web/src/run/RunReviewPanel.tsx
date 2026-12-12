import { RunSnapshot } from "../api/client";
import { ReviewPanel } from "../review/ReviewPanel";

export function RunReviewPanel({ run }: { run: RunSnapshot }) {
  const baseUrl = "/api/runs/" + encodeURIComponent(run.run_id) + "/reviews";
  return (
    <ReviewPanel
      baseUrl={baseUrl}
      title="运行复盘"
      startLabel="评测本次运行"
      canStart={!run.lock.locked}
      startHint={run.lock.locked ? "运行持有锁，请稍候" : ""}
      configurationVersions={run.configuration_versions}
      isStale={(report) => {
        const entry = report.runs[0];
        return Boolean(entry?.run_revision && entry.run_revision !== run.updated_at);
      }}
    />
  );
}
