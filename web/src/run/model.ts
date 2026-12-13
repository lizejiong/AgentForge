import { RunSnapshot, SSEEvent, StepState, TaskDAGItem } from "../api/client";

export const stages = ["stage1", "stage2", "stage3"] as const;
export type Stage = (typeof stages)[number];
export type Tone = "neutral" | "active" | "good" | "warning" | "danger";

export const stageName: Record<Stage, string> = {
  stage1: "规格设计",
  stage2: "隔离实现",
  stage3: "审查与验收",
};

export function isStage(value: string): value is Stage {
  return value === "stage1" || value === "stage2" || value === "stage3";
}

export function runTitle(run: RunSnapshot): string {
  return run.title || run.run_slug;
}

export const terminalRun = (status: string) =>
  status === "COMPLETED" || status === "CANCELED" || status === "FAILED";

const states: Record<string, { label: string; tone: Tone }> = {
  INIT: { label: "准备中", tone: "neutral" },
  PENDING: { label: "未开始", tone: "neutral" },
  SKIPPED: { label: "本次跳过", tone: "neutral" },
  RUNNING: { label: "进行中", tone: "active" },
  MERGING: { label: "合并中", tone: "active" },
  COMPLETED: { label: "已完成", tone: "good" },
  PAUSED_HITL: { label: "等待人工处理", tone: "warning" },
  PENDING_REVERIFY: { label: "待复验", tone: "warning" },
  ESCALATED: { label: "需要处理", tone: "danger" },
  FAILED: { label: "失败", tone: "danger" },
  CANCELED: { label: "已取消", tone: "neutral" },
  CANCELING: { label: "正在取消", tone: "warning" },
  CANCEL_PENDING_CLEANUP: { label: "待确认清理", tone: "warning" },
  STALE: { label: "报告过期待复验", tone: "warning" },
  UNAVAILABLE: { label: "仓库不可用", tone: "danger" },
  pending: { label: "待启动", tone: "neutral" },
  reference: { label: "只读参考", tone: "neutral" },
};

export function statusInfo(status: string) {
  return states[status] ?? { label: status, tone: "neutral" as const };
}

export function stageStatus(run: RunSnapshot, stage: Stage): string {
  const order: readonly string[] = run.planned_stages?.length ? run.planned_stages
    : run.entry_mode === "verify" ? ["stage3"]
    : ["stage2", "stage3"];
  const index = order.indexOf(stage);
  if (index < 0) return "SKIPPED";
  if (run.status === "COMPLETED" || index < order.indexOf(run.current_stage)) return "COMPLETED";
  return stage === run.current_stage ? run.status : "PENDING";
}

const stepNames: Record<string, string> = {
  "S2-IngestSpec": "载入实施规格",
  "S2-LiteClarify": "确认实施范围",
  "S2-LiteClarifyDecision": "确认澄清决定",
  "S2-Baseline": "检查项目基线",
  "S2-Plan": "制定实施计划",
  "S2-PlanGate": "检查实施计划",
  "S2-Wave": "执行任务波次",
  "S2-Task": "执行任务",
  "S2-Merge": "合并任务改动",
  "S2-Rework": "修正实施改动",
  "S2-BasicCheck": "执行基础检查",
  "S2-DiffGate": "检查改动范围",
  "S2-PublishChange": "归档变更包",
  "S3-FreezeRules": "确认验收规则",
  "S3-CR": "代码审查",
  "S3-Fix": "修复审查问题",
  "S3-ReReview": "重新审查",
  "S3-TestGen": "补齐测试",
  "S3-TestScope": "核对测试改动",
  "S3-AutoTests": "执行测试并收集证据",
  "S3-Triage": "排查测试失败",
  "S3-Audit": "核对验收标准",
  "S3-FinalApproval": "最终验收审批",
  "R-Analyze": "分析资料与仓库",
  "R-Impact": "筛选候选仓库",
  "R-Plan": "编制交付计划",
  "R-TD": "编制技术设计 (TD)",
  "R-Dispatch": "派发仓库运行",
  "R-Integration": "跨仓联调验收",
  init: "准备运行",
  completed: "运行结束",
};

export function stepName(key: string, tasks: TaskDAGItem[] = []): string {
  const [operation, suffix] = key.split(":", 2);
  const task = operation === "S2-Task" ? tasks.find((item) => item.id === suffix) : undefined;
  if (task) return task.title;
  const label = stepNames[operation];
  const friendlySuffix = suffix?.match(/^r(\d+)$/i) ? `第 ${suffix.slice(1)} 轮` : suffix;
  return label ? [label, friendlySuffix].filter(Boolean).join(" · ") : key;
}

export function stageSteps(run: RunSnapshot, stage: Stage): StepState[] {
  return run.steps.filter((step) => step.stage === stage && step.cycle === run.current_cycle);
}

export function activeSteps(run: RunSnapshot): StepState[] {
  if (!isStage(run.current_stage)) return [];
  return stageSteps(run, run.current_stage).filter((step) => ["RUNNING", "MERGING", "PENDING_REVERIFY"].includes(step.status));
}

export interface ArtifactItem {
  id: string;
  title: string;
  kind: "file" | "diff" | "findings" | "acceptance" | "tests";
  technical?: boolean;
}

const artifactNames: Record<string, string> = {
  "spec/prd.md": "需求规格",
  "spec/td.md": "技术设计 (TD)",
  "spec/context.md": "交付上下文与契约",
  "spec/requirement.json": "需求溯源信息",
  "spec/repo-context.md": "仓库上下文",
  "spec/decisions.yaml": "澄清决定",
  "spec/questions.yaml": "澄清问题",
  "spec/spec-bundle.yaml": "规格包",
  "impl/tasks.md": "实施任务计划",
  "impl/tasks.yaml": "任务计划源码",
  "impl/diff-summary.md": "变更包摘要",
  "impl/change-bundle.yaml": "变更包源码",
  "impl/repo-baseline.yaml": "基线检查结果",
  "verify/delivery-summary.md": "交付摘要",
  "verify/acceptance-report.md": "验收报告",
  "verify/test-report.md": "测试证据",
  "verify/code-review-report.md": "代码审查报告",
  "verify/findings.yaml": "审查问题源码",
  "verify/acceptance-report.yaml": "验收报告源码",
  "verify/test-report.yaml": "测试证据源码",
  "verify/verification-rules.yaml": "验收规则",
};

const leadArtifacts: Record<Stage, string[]> = {
  stage1: ["spec/prd.md", "spec/td.md", "spec/context.md"],
  stage2: ["impl/tasks.md", "$diff", "impl/diff-summary.md"],
  stage3: [
    "$acceptance",
    "verify/acceptance-report.md",
    "$diff",
    "$findings",
    "$tests",
    "verify/test-report.md",
    "verify/delivery-summary.md",
  ],
};

export function draftPaths(run: RunSnapshot): string[] {
  const paths = run.status === "PAUSED_HITL" ? run.pause_context.draft_paths : null;
  if (!Array.isArray(paths)) return [];
  const prefix = ".agentforge/runs/" + run.run_slug + "/";
  return paths.filter((item): item is string => typeof item === "string")
    .map((path) => path.startsWith(prefix) ? path.slice(prefix.length) : path);
}

export function artifactsForStage(run: RunSnapshot, stage: Stage): ArtifactItem[] {
  const scope = { stage1: "spec/", stage2: "impl/", stage3: "verify/" }[stage];
  const main = leadArtifacts[stage];
  const drafts = draftPaths(run);
  const hasStructuredAcceptance =
    stage === "stage3" && run.artifacts_list.includes("verify/acceptance-report.yaml");
  const hasStructuredTests =
    stage === "stage3" && run.artifacts_list.includes("verify/test-report.yaml");
  const list: ArtifactItem[] = run.artifacts_list
    .filter((path) => path.startsWith(scope))
    .map((path) => {
      const replacedByStructured =
        (path === "verify/acceptance-report.md" && hasStructuredAcceptance) ||
        (path === "verify/test-report.md" && hasStructuredTests);
      return {
        id: path,
        title: artifactNames[path] ?? path.split("/").pop() ?? path,
        kind: "file",
        technical:
          replacedByStructured ||
          (!main.includes(path) && !drafts.includes(path) && !path.endsWith(".md")),
      };
    });
  if (
    (stage === "stage2" || stage === "stage3") &&
    (list.length || run.submitted_commit_sha || run.verified_commit_sha)
  ) {
    list.push({ id: "$diff", title: "业务代码变更", kind: "diff" });
  }
  if (hasStructuredAcceptance) {
    list.push({ id: "$acceptance", title: "验收报告", kind: "acceptance" });
  }
  if (hasStructuredTests) {
    list.push({ id: "$tests", title: "测试证据", kind: "tests" });
  }
  if (stage === "stage3" && run.artifacts_list.includes("verify/findings.yaml")) {
    list.push({ id: "$findings", title: "审查问题", kind: "findings" });
  }
  return [...main.flatMap((id) => list.filter((item) => item.id === id)),
    ...list.filter((item) => !main.includes(item.id))];
}

export function eventStage(event: SSEEvent): Stage | undefined {
  const stage = event.payload.stage;
  if (typeof stage === "string" && isStage(stage)) return stage;
  const step = event.step_key?.match(/^S([123])-/);
  return step ? stages[Number(step[1]) - 1] : undefined;
}

export function artifactForEvent(event: SSEEvent): string | undefined {
  const step = event.step_key ?? "";
  if (step.includes("PRD")) return "spec/prd.md";
  if (step === "R-TD") return "spec/td.md";
  if (step.startsWith("S2-Task") || event.event_type === "task.merged") return "$diff";
  if (step.startsWith("S2-Plan")) return "impl/tasks.md";
  if (step === "S3-AutoTests" || step.startsWith("S3-TestGen")) return "$tests";
  if (step === "S3-CR" || step.startsWith("S3-ReReview")) return "$findings";
  if (step === "S3-Audit" || event.event_type === "run.completed") return "$acceptance";
  return undefined;
}

export const eventDetail = (event: SSEEvent) =>
  [event.payload.message, event.payload.text, event.payload.error_summary, event.payload.error]
    .find((value): value is string => typeof value === "string" && value.length > 0) ?? "";

export function describeEvent(event: SSEEvent, tasks: TaskDAGItem[] = []): { title: string; tone: Tone } | null {
  const step = event.step_key ? stepName(event.step_key, tasks) : "";
  const stage = eventStage(event);
  const label = stage ? stageName[stage] : "";
  switch (event.event_type) {
    case "run.created": return { title: "创建运行", tone: "neutral" };
    case "stage.started": return { title: "进入" + label, tone: "active" };
    case "stage.completed": return { title: label + (event.payload.passed === false ? "未通过" : "已完成"), tone: event.payload.passed === false ? "danger" : "good" };
    case "run.paused_hitl": return { title: (step || "流程") + " · 等待人工处理", tone: "warning" };
    case "run.escalated": return { title: (step || "流程") + " · 暂停待处理", tone: "danger" };
    case "run.completed": return { title: "运行已完成", tone: "good" };
    case "run.canceled": return { title: "运行已取消", tone: "neutral" };
    case "run.cancel_requested": return { title: "已请求取消", tone: "warning" };
    case "run.cancel_pending_cleanup": return { title: "等待确认清理", tone: "warning" };
    case "run.cross_stage_rollback": return { title: "流程回退 · 进入新一轮", tone: "warning" };
    case "run.reverify_started": return { title: "开始新一轮验收复核", tone: "active" };
    case "run.rollback_cap_exceeded": return { title: "流程已达到回退上限", tone: "danger" };
    case "wave.failed": return { title: "任务波次失败", tone: "danger" };
    case "task.merged": return { title: step + " · 已合入", tone: "good" };
    case "reconcile.merge_recovered": return { title: "已恢复合并记录", tone: "good" };
    case "stage3.final_approval_stale": return { title: "验收结果已过期 · 重新核验", tone: "warning" };
    case "step.updated": {
      const state = String(event.payload.status ?? "");
      if (!["RUNNING", "COMPLETED", "FAILED", "PENDING_REVERIFY"].includes(state)) return null;
      const info = statusInfo(state);
      const attempt = typeof event.payload.attempt === "number" && event.payload.attempt > 1
        ? "（第 " + event.payload.attempt + " 次）" : "";
      return { title: step + " · " + info.label + attempt, tone: info.tone };
    }
    case "requirement.created": return { title: "创建需求", tone: "neutral" };
    case "requirement.analysis_started": return { title: "开始分析资料与仓库", tone: "active" };
    case "requirement.impact_selected": return { title: "已筛选候选仓库", tone: "good" };
    case "requirement.plan_generated": return { title: "已生成交付计划", tone: "good" };
    case "requirement.analysis_failed": return { title: "资料分析失败", tone: "danger" };
    case "requirement.td_started": return { title: "开始编制技术设计 (TD)", tone: "active" };
    case "requirement.td_generated": return { title: "已生成技术设计 (TD)", tone: "good" };
    case "requirement.td_failed": return { title: "技术设计生成失败", tone: "danger" };
    case "requirement.plan_approved": return { title: "已批准交付计划", tone: "good" };
    case "requirement.repo_dispatched": return { title: (step || "派发仓库运行"), tone: "active" };
    case "requirement.repo_delivered": return { title: String(event.payload.message ?? "已完成仓库交付"), tone: "good" };
    case "requirement.integration_checked":
      return {
        title: event.payload.passed === false ? "跨仓联调失败" : "跨仓联调通过",
        tone: event.payload.passed === false ? "danger" : "good",
      };
    case "invocation.started":
      return event.step_key?.startsWith("R-") ? { title: (step || "分析") + " · Agent 执行中", tone: "active" } : null;
    case "invocation.finished":
      return event.payload.exit_reason === "succeeded" ? null : { title: step + " · Agent 调用未完成", tone: "warning" };
    default: return null;
  }
}

export function displayTime(ts: string): string {
  return new Date(ts).toLocaleTimeString("zh-CN", { hour12: false });
}

export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "0 秒";
  const totalSec = Math.round(ms / 1000);
  if (totalSec < 60) return `${(ms / 1000).toFixed(1)} 秒`;
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  if (mins < 60) return secs > 0 ? `${mins} 分 ${secs} 秒` : `${mins} 分钟`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  return remMins > 0 ? `${hours} 小时 ${remMins} 分` : `${hours} 小时`;
}

export function formatDateTime(ts: string): string {
  if (!ts) return "—";
  const date = new Date(ts);
  if (Number.isNaN(date.getTime())) return ts;
  return date.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

export function formatTokens(count: number): string {
  if (!Number.isFinite(count) || count <= 0) return "0";
  if (count >= 1_000_000) return `${(count / 1_000_000).toFixed(2)}M`;
  if (count >= 1_000) return `${(count / 1_000).toFixed(1)}K`;
  return String(count);
}

export const entryModeLabel: Record<string, string> = {
  standard: "标准交付",
  lite: "快速交付",
  manual: "手写方案",
  requirement: "来自需求",
  verify: "独立验收",
};
