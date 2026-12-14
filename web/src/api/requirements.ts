import {
  apiFetch,
  type AgentOverrideConfig,
  type AvailableSkill,
  type RoleDiagnostic,
  type SSEEvent,
  type StreamStatus,
} from "./client";

export interface Repository {
  repo_id: string;
  path: string;
  base_ref: string;
  description: string;
}

export interface IntegrationPreset {
  id: string;
  name: string;
  command: string;
  repo_ids: string[];
  description: string;
}

export interface RepoCommandReadiness {
  ready: boolean;
  profile: string | null;
  org_profile_applied: boolean;
  has_repo_config: boolean;
  build: string | null;
  lint: string | null;
  self_check: string | null;
  test: string | null;
  warning: string | null;
}

export interface BusinessProject {
  project_id: string;
  name: string;
  repositories: Repository[];
  integration_presets?: IntegrationPreset[];
  agent?: AgentOverrideConfig | null;
}

export interface BusinessProjectRolesResponse {
  project_id: string;
  project_name: string;
  agent_override: AgentOverrideConfig | null;
  roles: RoleDiagnostic[];
  available_skills: AvailableSkill[];
}

export interface ProjectsResponse {
  projects: BusinessProject[];
  repo_readiness?: Record<string, RepoCommandReadiness>;
  default_repo_readiness?: RepoCommandReadiness | null;
  org_config_path?: string | null;
}

export type CandidateRole = "suggest" | "write" | "reference";
export type RequirementEntryMode = "standard" | "lite" | "verify";

export interface CandidateRequest {
  repo_id: string;
  role: CandidateRole;
  base_ref?: string;
  target_ref?: string;
}

export interface Candidate {
  repo_id: string;
  role: CandidateRole;
  base_ref: string;
  base_commit_sha: string;
  target_ref?: string | null;
  target_commit_sha?: string | null;
  path: string;
  description?: string;
}

export interface RequirementRequest {
  project_id: string;
  title: string;
  description: string;
  entry_mode: RequirementEntryMode;
  hitl_mode: "standard" | "auto";
  candidates: CandidateRequest[];
  integration_preset_ids?: string[];
}

export type RequirementLifecycleStatus =
  | "draft"
  | "ready"
  | "running"
  | "waiting"
  | "blocked"
  | "integration"
  | "retest"
  | "accepted";

export interface RequirementInfo {
  requirement_id: string;
  title: string;
  project_id: string;
  project_name: string;
  entry_mode?: RequirementEntryMode;
  version: number;
  created_at: string;
  approved_at: string | null;
  status: RequirementLifecycleStatus;
  current_stage: "stage1" | "stage2" | "stage3";
  stage_states: Record<string, string>;
  next_action: string;
  repo_ids: string[];
  writable_count: number;
  run_ids: Record<string, string>;
}

export interface SourceDocument {
  source_id: string;
  name: string;
  kind: "text" | "image";
  media_type: string;
  sha256: string;
  content: string;
  notes: string[];
}

export interface Acceptance {
  id: string;
  description: string;
  scope: "repository" | "integration";
  repo_ids: string[];
  req_ids: string[];
  required: boolean;
  command: string;
}

export interface Clarification {
  id: string;
  question: string;
  recommended: string;
  decision: string;
}

export interface DeliveryPlan {
  goal: string;
  non_goals: string[];
  repositories: { repo_id: string; role: "write" | "reference"; scope: string }[];
  requirements: { id: string; title: string; description: string; repo_ids: string[] }[];
  acceptance: Acceptance[];
  contracts: { id: string; repo_ids: string[]; content: string }[];
  dependencies: { producer: string; consumer: string }[];
  clarifications: Clarification[];
}

export interface RepositoryDelivery {
  mode: "merge" | "squash" | "pr";
  target_branch: string;
  source_branch: string;
  commit_sha: string;
  pr_url: string;
  pr_number: number | null;
  draft: boolean;
  delivered_at: string;
}

export interface RequirementRecord {
  requirement_id: string;
  title: string;
  project_id: string;
  entry_mode?: RequirementEntryMode;
  integration_preset_ids?: string[];
  version: number;
  created_at: string;
  approved_at: string | null;
  hitl_mode: "standard" | "auto";
  description: string;
  candidates: Candidate[];
  sources: SourceDocument[];
  plan: DeliveryPlan | null;
  td_markdown?: string;
  previous_requirement_id: string | null;
  run_ids: Record<string, string>;
  deliveries?: Record<string, RepositoryDelivery>;
  dispatch_error: string | null;
}

export interface RepositoryProgress {
  repo_id: string;
  run_id: string | null;
  status: string;
  branch: string | null;
  verified_commit_sha: string | null;
  current_stage: string | null;
  current_step: string | null;
  pause_kind: string | null;
  detail: string;
}

export interface EvidenceAttachment {
  attachment_id: string;
  name: string;
  media_type: string;
  sha256: string;
}

export interface IntegrationEvidence {
  ac_id: string;
  versions: Record<string, string>;
  passed: boolean;
  details: string;
}

export interface IntegrationProgress {
  ac_id: string;
  status: "pending" | "stale" | "passed" | "failed";
  expected_versions: Record<string, string>;
  evidence: (IntegrationEvidence & {
    origin: "automatic" | "external";
    recorded_at: string;
    attachments?: EvidenceAttachment[];
  }) | null;
}

export interface IntegrationRepoFixPlan {
  repo_id: string;
  action: "fix" | "no_change";
  summary: string;
  instructions: string;
}

export interface IntegrationTriagePayload {
  root_cause_summary: string;
  classification: "single_repo" | "multi_repo" | "contract_or_spec" | "environment";
  affected_repos: string[];
  fix_plans: IntegrationRepoFixPlan[];
  recommended_next_step: string;
}

export interface IntegrationFeedbackRecord {
  feedback_id: string;
  versions: Record<string, string>;
  description: string;
  logs: string;
  attachments: EvidenceAttachment[];
  created_at: string;
  triage: IntegrationTriagePayload | null;
  triaged_at: string | null;
  triage_error: string | null;
  status: "triaged" | "dispatched" | "resolved" | "dismissed";
  dispatched_repos: string[];
  dispatched_at: string | null;
}

export interface IntegrationApprovalRecord {
  versions: Record<string, string>;
  note: string;
  approved_at: string;
}

export interface CrossRepoIntegrationSummary {
  required: boolean;
  ready: boolean;
  status:
    | "not_applicable"
    | "waiting_repos"
    | "pending"
    | "stale"
    | "passed"
    | "issue_open"
    | "fixing";
  expected_versions: Record<string, string>;
  repo_branches: Record<string, string>;
  approval: IntegrationApprovalRecord | null;
  feedbacks: IntegrationFeedbackRecord[];
}

export interface RepoAcceptanceOverview {
  repo_id: string;
  role: "write" | "reference";
  scope: string;
  run_id: string | null;
  status: string;
  branch: string | null;
  base_ref: string | null;
  base_commit_sha: string | null;
  submitted_commit_sha: string | null;
  verified_commit_sha: string | null;
  report_valid: boolean | null;
  report_validity_detail: string | null;
  pause_kind: string | null;
  changed_files_count: number;
  acceptance_passed: boolean | null;
  result_line: string;
  check_scope_line: string;
  blocking_reasons: string[];
  verdicts: {
    ac_id: string;
    required: boolean;
    status: "Verified" | "Failed" | "Unverifiable";
    evidence_case_ids: string[];
    rationale: string;
    config_guidance?: string | null;
  }[];
  fix_trail_count: number;
  test_summary: {
    total: number;
    passed: number;
    failed: number;
    skipped: number;
    pass_rate: number;
    duration_ms: number;
    exit_code: number;
    parse_mode: string;
    e2e_status: string;
  } | null;
  findings_summary: {
    total: number;
    open: number;
    fixed: number;
    verified: number;
    waived: number;
    blocking_open: number;
  } | null;
  delivery?: RepositoryDelivery | null;
}

export interface RequirementAcceptanceOverview {
  requirement_id: string;
  status: RequirementLifecycleStatus;
  summary: {
    repo_total: number;
    repo_verified: number;
    repo_ac_total: number;
    repo_ac_verified: number;
    repo_ac_failed: number;
    integration_required_total: number;
    integration_required_passed: number;
    integration_failed: number;
    test_total: number;
    test_passed: number;
    test_failed: number;
    findings_total: number;
    findings_open: number;
    findings_blocking_open: number;
  };
  repositories: RepoAcceptanceOverview[];
}

export interface RequirementStatus {
  requirement: RequirementRecord;
  status: RequirementLifecycleStatus;
  prd_markdown: string;
  repositories: RepositoryProgress[];
  integration: IntegrationProgress[];
  cross_repo_integration?: CrossRepoIntegrationSummary;
}

const urlFor = (id: string, path = "") => `/api/requirements/${encodeURIComponent(id)}${path}`;
const post = (id: string, path: string, body?: object) =>
  apiFetch<RequirementStatus>(urlFor(id, path), { method: "POST", body: body && JSON.stringify(body) });

export const requirementsApi = {
  projects: (signal?: AbortSignal) => apiFetch<ProjectsResponse>("/api/business-projects", { signal }),
  saveProject: (project: BusinessProject) =>
    apiFetch<BusinessProject>("/api/business-projects", {
      method: "PUT",
      body: JSON.stringify(project),
    }),
  ensureDefaultProject: () =>
    apiFetch<{ project: BusinessProject; repo_id: string }>("/api/business-projects/default", {
      method: "POST",
    }),
  projectRoles: (projectId: string, signal?: AbortSignal) =>
    apiFetch<BusinessProjectRolesResponse>(
      `/api/business-projects/${encodeURIComponent(projectId)}/roles`,
      { signal },
    ),
  list: (signal?: AbortSignal) => apiFetch<{ requirements: RequirementInfo[] }>("/api/requirements", { signal }),
  status: (id: string, signal?: AbortSignal) => apiFetch<RequirementStatus>(urlFor(id), { signal }),
  sourceRawUrl: (id: string, sourceId: string) =>
    urlFor(id, `/sources/${encodeURIComponent(sourceId)}/raw`),
  evidenceAttachmentRawUrl: (id: string, attachmentId: string) =>
    urlFor(id, `/evidence-attachments/${encodeURIComponent(attachmentId)}/raw`),
  acceptanceOverview: (id: string, signal?: AbortSignal) =>
    apiFetch<RequirementAcceptanceOverview>(urlFor(id, "/acceptance-overview"), { signal }),
  create: (spec: RequirementRequest, files: File[]) => {
    const body = new FormData();
    body.set("spec", JSON.stringify(spec));
    files.forEach((file) => body.append("files", file));
    return apiFetch<RequirementStatus>("/api/requirements", { method: "POST", body });
  },
  analyze: (id: string, feedback?: string, images?: File[]) => {
    if (images && images.length > 0) {
      const body = new FormData();
      if (feedback?.trim()) body.set("feedback", feedback.trim());
      images.forEach((img) => body.append("images", img));
      return apiFetch<RequirementStatus>(urlFor(id, "/analyze"), { method: "POST", body });
    }
    return post(id, "/analyze", feedback?.trim() ? { feedback: feedback.trim() } : undefined);
  },
  savePlan: (id: string, plan: DeliveryPlan) =>
    apiFetch<RequirementStatus>(urlFor(id, "/plan"), {
      method: "PUT",
      body: JSON.stringify(plan),
    }),
  generateTd: (id: string, feedback?: string, images?: File[]) => {
    if (images && images.length > 0) {
      const body = new FormData();
      if (feedback?.trim()) body.set("feedback", feedback.trim());
      images.forEach((img) => body.append("images", img));
      return apiFetch<RequirementStatus>(urlFor(id, "/td"), { method: "POST", body });
    }
    return post(id, "/td", feedback?.trim() ? { feedback: feedback.trim() } : undefined);
  },
  saveTd: (id: string, tdMarkdown: string) =>
    apiFetch<RequirementStatus>(urlFor(id, "/td"), {
      method: "PUT",
      body: JSON.stringify({ td_markdown: tdMarkdown }),
    }),
  approve: (id: string, plan: DeliveryPlan) => post(id, "/approve", plan),
  dispatch: (id: string) => post(id, "/run"),
  revise: (id: string) => post(id, "/revise"),
  evidence: (id: string, evidence: IntegrationEvidence, images?: File[]) => {
    if (images && images.length > 0) {
      const body = new FormData();
      body.set("payload", JSON.stringify(evidence));
      images.forEach((img) => body.append("images", img));
      return apiFetch<RequirementStatus>(urlFor(id, "/evidence"), { method: "POST", body });
    }
    return post(id, "/evidence", evidence);
  },
  test: (id: string, acId: string) => post(id, `/checks/${encodeURIComponent(acId)}`),
  approveIntegration: (id: string, note = "") =>
    post(id, "/integration/approve", note.trim() ? { note: note.trim() } : {}),
  submitIntegrationFeedback: (id: string, description: string, logs = "", images?: File[]) => {
    if (images && images.length > 0) {
      const body = new FormData();
      body.set("description", description);
      if (logs.trim()) body.set("logs", logs.trim());
      images.forEach((img) => body.append("images", img));
      return apiFetch<RequirementStatus>(urlFor(id, "/integration/feedback"), {
        method: "POST",
        body,
      });
    }
    return post(id, "/integration/feedback", { description, logs });
  },
  dispatchIntegrationFix: (
    id: string,
    feedbackId: string,
    payload?: { repo_ids?: string[]; custom_instructions?: Record<string, string> },
  ) =>
    post(
      id,
      `/integration/feedback/${encodeURIComponent(feedbackId)}/fix`,
      payload ?? {},
    ),
  dismissIntegrationFeedback: (id: string, feedbackId: string) =>
    post(id, `/integration/feedback/${encodeURIComponent(feedbackId)}/dismiss`),
  reverifyRepo: (id: string, repoId: string) => post(id, `/repos/${encodeURIComponent(repoId)}/reverify`),
  mergeRepo: (id: string, repoId: string, strategy: "merge" | "squash" = "merge", targetBranch?: string) =>
    post(id, `/repos/${encodeURIComponent(repoId)}/merge`, {
      strategy,
      ...(targetBranch ? { target_branch: targetBranch } : {}),
    }),
  createRepoPr: (
    id: string,
    repoId: string,
    options?: { title?: string; base_branch?: string; draft?: boolean },
  ) => post(id, `/repos/${encodeURIComponent(repoId)}/pr`, options ?? {}),
  subscribeEvents: (
    id: string,
    afterSeq: number,
    onEvent: (event: SSEEvent) => void,
    onStatus: (status: StreamStatus) => void,
  ): EventSource => {
    const es = new EventSource(`${urlFor(id, "/events")}?envelope=true&after_seq=${afterSeq}`);
    es.onopen = () => onStatus("connected");
    es.onerror = () => onStatus(es.readyState === EventSource.CLOSED ? "offline" : "reconnecting");
    const receive = (message: MessageEvent<string>) => {
      try {
        const event = JSON.parse(message.data) as SSEEvent;
        if (event?.run_id === id && Number.isSafeInteger(event.seq)) onEvent(event);
      } catch {
        // Ignore malformed events.
      }
    };
    es.onmessage = receive;
    es.addEventListener("run.event", receive);
    return es;
  },
};
