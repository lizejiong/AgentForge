import { RequirementStatus } from "../api/requirements";
import { ReviewPanel } from "./ReviewPanel";

const STOPPED = new Set(["COMPLETED", "FAILED", "CANCELED", "ESCALATED"]);

export function getRequirementReviewAvailability(snapshot: RequirementStatus): {
  canStart: boolean;
  startHint: string;
} {
  const { requirement, repositories } = snapshot;
  if (!requirement.approved_at) {
    return { canStart: false, startHint: "请先批准需求交付计划" };
  }
  const runIds = Object.values(requirement.run_ids ?? {});
  if (runIds.length === 0) {
    return { canStart: false, startHint: "尚未创建任何仓库运行" };
  }
  const activeRepo = repositories.find(
    (repo) => repo.run_id && !STOPPED.has(repo.status),
  );
  if (activeRepo) {
    return { canStart: false, startHint: `${activeRepo.repo_id} 仍在运行` };
  }
  return { canStart: true, startHint: "" };
}

export function RequirementReviewPanel({
  snapshot,
  onSelectRepo,
}: {
  snapshot: RequirementStatus;
  onSelectRepo?: (repoId: string) => void;
}) {
  const requirementId = snapshot.requirement.requirement_id;
  const { canStart, startHint } = getRequirementReviewAvailability(snapshot);
  const baseUrl = "/api/requirements/" + encodeURIComponent(requirementId) + "/reviews";

  return (
    <ReviewPanel
      baseUrl={baseUrl}
      title="需求复盘"
      startLabel="评测本次需求"
      canStart={canStart}
      startHint={startHint}
      onSelectRepo={onSelectRepo}
      showRepoBreakdown
      groupByScope
    />
  );
}
