import {
  apiFetch,
  type AgentOverrideConfig,
  type AvailableSkill,
  type RoleDiagnostic,
  type SSEEvent,
  type StreamStatus,
} from "./client";

import type { Classification, DocRef, ExternalGovernance, ExternalReference, ExternalRun } from "./external";

export interface ManagedRepository {
  managed_repo_id: string;
  repo_id: string;
  remote: string;
  branch: string;
  status: string;
  last_fetch_at?: string | null;
  error?: string;
  cleanup_identity?: string | null;
}

export interface Repository {
  source_mode?: "local" | "managed";
  managed_repo_id?: string | null;
  remote?: string;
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
  org_profile_applied?: boolean;
  has_repo_config?: boolean;
  build: string[] | null;
  lint: string[] | null;
  self_check: string[] | null;
  test: string[] | null;
  warning: string | null;
}

export interface ProjectE2eConfig {
  base_url: string;
  backend_url: string;
  frontend_service_mode: "external" | "managed";
  managed_port_mode?: "fixed" | "auto";
  dev_server_command: string[];
  dev_server_ready_url: string;
  dev_server_env: Record<string, string>;
  auth_mode: "none" | "cookie" | "password";
  login_url: string;
  auth_user: string;
  openai_base_url: string;
  midscene_model_name: string;
  e2e_env: Record<string, string>;
}

export interface BusinessProject {
  project_id: string;
  name: string;
  repositories: Repository[];
  integration_presets?: IntegrationPreset[];
  agent?: AgentOverrideConfig | null;
  e2e_config?: ProjectE2eConfig | null;
  external_resources?: ExternalGovernance;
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

export interface VerifyPreview {
  base_commit_sha: string;
  target_commit_sha: string;
  commits: number;
  files: number;
  additions: number;
  deletions: number;
}

export interface CandidateRequest {
  repo_id: string;
  role: CandidateRole;
  base_ref?: string;
  target_ref?: string;
  expected_base_commit_sha?: string;
  expected_target_commit_sha?: string;
}

export interface Candidate {
  source_mode?: "local" | "managed";
  remote?: string;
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
  external_doc_refs?: DocRef[];
  data_classification?: Classification;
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
  tasks?: RepositoryProgress[];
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
  command: string[] | null;
}

export interface Clarification {
  id: string;
  question: string;
  recommended: string;
  decision: string;
  category?: "ambiguity" | "source_conflict";
  conflict_sources?: string[];
  decision_audit?: { actor: string; confirmed_at: string; revision: number; evidence_refs: string[] } | null;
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
  e2e_test_plan?: E2eTestPlan | null;
  external_references?: ExternalReference[];
}

export interface RepositoryDelivery {
  mode: "merge" | "squash" | "pr";
  target_branch: string;
  source_branch: string;
  commit_sha: string;
  head_commit_sha?: string;
  remote?: string;
  provider?: string;
  state?: string;
  pr_url: string;
  pr_number: number | null;
  draft: boolean;
  delivered_at: string;
}

export interface RequirementRecord {
  builds?: Record<string, {
    commit: string;
    manual: boolean;
    tools: Record<string, string>;
    versions: Record<string, string>;
    project: {test: string[] | null; build: string[] | null};
  }>;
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
  pending_deliveries?: Record<string, RepositoryDelivery>;
  dispatch_error: string | null;
  external_doc_refs?: DocRef[];
  external_drift?: ExternalRun["observations"];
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
  source?: "manual" | "integration" | "e2e";
  e2e_run_id?: string | null;
  e2e_snapshot?: E2eAcceptanceSnapshot | null;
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

export interface E2eAcceptanceSnapshot {
  external_env_targets?: Record<string, string>;
  external_env_versions?: Record<string, string>;
  external_receipt_digests?: Record<string, string>;
  versions: Record<string, string>;
  plan_hash: string;
  revision: number;
}

export interface E2ePlannedCase {
  case_id: string;
  ac_ids: string[];
  action: "create" | "update" | "reuse";
  target_path: string;
  summary: string;
  required: boolean;
  kind: "api_flow" | "web_ui";
}

export interface E2eTestPlan {
  enabled: boolean;
  target_repo_id: string | null;
  cases: E2ePlannedCase[];
  regression_tags: string[];
  notes: string;
}

export interface E2eCounts {
  total: number;
  passed: number;
  failed: number;
  skipped: number;
  error: number;
}

export interface E2eFailedRequest {
  method: string;
  url: string;
  status: number | null;
  trace_id: string;
  duration_ms: number;
  headers: Record<string, string>;
  response_snippet: string;
}

export interface E2eCaseAttempt {
  attempt: number;
  status: "passed" | "failed" | "skipped" | "error";
  duration_ms: number;
  trace_id: string;
  error_summary: string;
  video_status: "playable" | "expired" | "not_recorded" | "record_failed";
  video_path: string | null;
  screenshot_path: string | null;
}

export interface E2eCaseResult {
  case_id: string;
  slug: string;
  name: string;
  ac_ids: string[];
  tags: string[];
  kind: "api_flow" | "web_ui";
  sensitive: boolean;
  status: "passed" | "failed" | "skipped" | "error";
  duration_ms: number;
  trace_id: string;
  error_summary: string;
  failed_requests: E2eFailedRequest[];
  console_errors: string[];
  video_status: "playable" | "expired" | "not_recorded" | "record_failed";
  video_path: string | null;
  screenshot_path: string | null;
  screenshot_attachment_id: string | null;
  attempts: E2eCaseAttempt[];
}

export type E2eRunStatus =
  | "queued"
  | "running"
  | "passed"
  | "failed"
  | "error"
  | "canceled"
  | "timed_out"
  | "interrupted";

export interface E2eRunSummary {
  schema_version: string;
  e2e_run_id: string;
  sequence: number;
  requirement_id: string;
  repo_id: string;
  purpose: "acceptance" | "diagnostic";
  origin: "local_run" | "imported";
  scope: "req" | "p0" | "all";
  base_url: string;
  auth_mode: "none" | "cookie" | "password";
  status: E2eRunStatus;
  counts: E2eCounts;
  duration_ms: number;
  snapshot: E2eAcceptanceSnapshot | null;
  environment_confirmed: boolean;
  execution_complete: boolean;
  planned_case_count: number | null;
  matched_required_case_ids: string[];
  missing_required_case_ids: string[];
  skipped_required_case_ids: string[];
  required_all_passed: boolean;
  parent_run_id: string | null;
  report_dir: string;
  import_digest: string | null;
  error_message: string;
  cleanup_pending?: boolean;
  managed_port?: number | null;
  managed_service_pid?: number | null;
  feedback_id: string | null;
  started_at: string;
  finished_at: string | null;
}

export interface E2eRunDetail {
  summary: E2eRunSummary;
  cases: E2eCaseResult[];
}

export interface E2eWaiverRecord {
  requirement_id: string;
  waiver_id: string;
  reason: string;
  waived_at: string;
  snapshot: E2eAcceptanceSnapshot;
  revoked_at: string | null;
}

export type E2eAcceptanceStatus =
  | "not_applicable"
  | "waiting_repos"
  | "pending"
  | "running"
  | "passed"
  | "failed"
  | "error"
  | "canceled"
  | "timed_out"
  | "interrupted"
  | "waived"
  | "stale";

export interface E2eAcceptanceSummary {
  enabled: boolean;
  ready: boolean;
  status: E2eAcceptanceStatus;
  current_snapshot: E2eAcceptanceSnapshot | null;
  latest_run: E2eRunSummary | null;
  latest_acceptance_run: E2eRunSummary | null;
  waiver: E2eWaiverRecord | null;
  required_case_ids: string[];
  missing_case_ids: string[];
  reasons: string[];
}

export interface E2eArtifactItem {
  path: string;
  name: string;
  size_bytes: number;
  media_type: string;
}

export interface E2eOverviewResponse {
  requirement_id: string;
  acceptance: E2eAcceptanceSummary;
  runs: E2eRunSummary[];
  waivers: E2eWaiverRecord[];
  project_e2e_config?: ProjectE2eConfig | null;
}

export interface E2eRunDetailResponse {
  summary: E2eRunSummary;
  detail: E2eRunDetail | null;
  artifacts?: E2eArtifactItem[];
}

export interface RunE2ePayload {
  base_url?: string;
  backend_url?: string;
  purpose?: "acceptance" | "diagnostic";
  scope?: "req" | "p0" | "all";
  environment_confirmed?: boolean;
  frontend_service_mode?: "external" | "managed";
  managed_port_mode?: "fixed" | "auto";
  dev_server_command?: string[];
  dev_server_env?: Record<string, string>;
  dev_server_ready_url?: string;
  dev_server_ready_timeout_sec?: number;
  case_ids?: string[];
  tags?: string[];
  grep?: string;
  timeout_sec?: number;
  env_overrides?: Record<string, string>;
  auth_mode?: "none" | "cookie" | "password";
  auth_cookie?: string;
  login_url?: string;
  auth_user?: string;
  auth_pass?: string;
  openai_api_key?: string;
  openai_base_url?: string;
  midscene_model_name?: string;
  sync?: boolean;
}

export interface RunE2eResponse {
  e2e_run_id: string;
  run: E2eRunSummary | null;
  status: RequirementStatus;
}

export interface RequirementStatus {
  requirement: RequirementRecord;
  status: RequirementLifecycleStatus;
  prd_markdown: string;
  repositories: RepositoryProgress[];
  integration: IntegrationProgress[];
  cross_repo_integration?: CrossRepoIntegrationSummary;
  e2e_acceptance?: E2eAcceptanceSummary;
}

export interface RequirementJob {
  job_id: string;
  requirement_id: string;
  kind: "analyze" | "td" | "integration_feedback" | "clone" | "fetch" | "create";
  result?: unknown;
  status: "running" | "completed" | "failed";
  started_at: string;
  finished_at: string | null;
  error: string | null;
}

const urlFor = (id: string, path = "") => `/api/requirements/${encodeURIComponent(id)}${path}`;
const post = (id: string, path: string, body?: object) =>
  apiFetch<RequirementStatus>(urlFor(id, path), { method: "POST", body: body && JSON.stringify(body) });

async function waitForRequirementJob(id: string, jobId: string): Promise<RequirementStatus> {
  while (true) {
    await new Promise((resolve) => window.setTimeout(resolve, 1200));
    const { jobs } = await apiFetch<{ jobs: RequirementJob[] }>(urlFor(id, "/jobs"));
    const match = jobs.find((item) => item.job_id === jobId);
    if (!match || match.status === "completed") {
      return apiFetch<RequirementStatus>(urlFor(id));
    }
    if (match.status === "failed") {
      throw new Error(match.error || "后台任务执行失败。");
    }
  }
}

const managedUrl = (project: string, repo?: string) =>
  `/api/business-projects/${encodeURIComponent(project)}/managed-repositories${repo ? "/" + encodeURIComponent(repo) : ""}`;

async function waitDeploymentJob(job: RequirementJob): Promise<unknown> {
  while (true) {
    await new Promise((resolve) => window.setTimeout(resolve, 1000));
    const current = await apiFetch<RequirementJob>(`/api/deployment/operations/${encodeURIComponent(job.job_id)}`);
    if (current.status === "completed") return current.result;
    if (current.status === "failed") throw new Error(current.error || "部署操作失败");
  }
}

export const requirementsApi = {
  managedRepositories: (project: string) =>
    apiFetch<{ repositories: ManagedRepository[] }>(managedUrl(project)),
  cloneManaged: async (project: string, body: { repo_id: string; remote: string; branch: string }) => {
    const { job } = await apiFetch<{ job: RequirementJob }>(managedUrl(project), {method: "POST", body: JSON.stringify(body)});
    await waitDeploymentJob(job);
  },
  fetchManaged: async (project: string, repo: string, branch?: string) => {
    const { job } = await apiFetch<{ job: RequirementJob }>(managedUrl(project, repo) + "/fetch", {method: "POST", body: JSON.stringify({branch})});
    await waitDeploymentJob(job);
  },
  managedBranches: (project: string, repo: string) =>
    apiFetch<{ branches: Record<string, string> }>(managedUrl(project, repo) + "/branches"),
  verifyPreview: (project: string, repo: string, base_ref: string, target_ref: string) =>
    apiFetch<VerifyPreview>(`/api/business-projects/${encodeURIComponent(project)}/repositories/${encodeURIComponent(repo)}/verify-preview`, {
      method: "POST", body: JSON.stringify({base_ref, target_ref}),
    }),
  withdrawManaged: (project: string, repo: string, managed_repo_id: string) =>
    apiFetch<{withdrawn: boolean}>(managedUrl(project, repo) + "/withdraw", {
      method: "POST", body: JSON.stringify({managed_repo_id}),
    }),
  cleanupManaged: (project: string, repo: string, identity: string) =>
    apiFetch<ManagedRepository>(managedUrl(project, repo) + "/cleanup", {method: "POST", body: JSON.stringify({identity})}),
  storage: () => apiFetch<{hub: {free_bytes: number; ready: boolean}, repositories: {free_bytes: number; ready: boolean}}>("/api/deployment/storage"),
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
  create: async (spec: RequirementRequest, files: File[], requirementId?: string) => {
    const body = new FormData();
    body.set("spec", JSON.stringify(spec));
    if (requirementId) body.set("requirement_id", requirementId);
    files.forEach((file) => body.append("files", file));
    const response = await apiFetch<RequirementStatus | {job: RequirementJob; requirement_id: string}>("/api/requirements", { method: "POST", body });
    if ("job" in response) {
      try { await waitDeploymentJob(response.job); }
      catch (cause) {
        // A restarted server may lose the in-memory operation but not a committed requirement.
        try { return await apiFetch<RequirementStatus>(urlFor(response.requirement_id)); }
        catch { throw cause; }
      }
      return apiFetch<RequirementStatus>(urlFor(response.requirement_id));
    }
    return response;
  },
  analyze: async (id: string, feedback?: string, images?: File[]): Promise<RequirementStatus> => {
    let payload: RequirementStatus | { job?: RequirementJob; status?: RequirementStatus };
    if (images && images.length > 0) {
      const body = new FormData();
      if (feedback?.trim()) body.set("feedback", feedback.trim());
      images.forEach((img) => body.append("images", img));
      payload = await apiFetch(urlFor(id, "/analyze?background=true"), { method: "POST", body });
    } else {
      payload = await apiFetch(urlFor(id, "/analyze?background=true"), {
        method: "POST",
        body: JSON.stringify(feedback?.trim() ? { feedback: feedback.trim() } : {}),
      });
    }
    if ("job" in payload && payload.job) {
      return waitForRequirementJob(id, payload.job.job_id);
    }
    return payload as RequirementStatus;
  },
  savePlan: (id: string, plan: DeliveryPlan) =>
    apiFetch<RequirementStatus>(urlFor(id, "/plan"), {
      method: "PUT",
      body: JSON.stringify(plan),
    }),
  generateTd: async (id: string, feedback?: string, images?: File[]): Promise<RequirementStatus> => {
    let payload: RequirementStatus | { job?: RequirementJob; status?: RequirementStatus };
    if (images && images.length > 0) {
      const body = new FormData();
      if (feedback?.trim()) body.set("feedback", feedback.trim());
      images.forEach((img) => body.append("images", img));
      payload = await apiFetch(urlFor(id, "/td?background=true"), { method: "POST", body });
    } else {
      payload = await apiFetch(urlFor(id, "/td?background=true"), {
        method: "POST",
        body: JSON.stringify(feedback?.trim() ? { feedback: feedback.trim() } : {}),
      });
    }
    if ("job" in payload && payload.job) {
      return waitForRequirementJob(id, payload.job.job_id);
    }
    return payload as RequirementStatus;
  },
  saveTd: (id: string, tdMarkdown: string) =>
    apiFetch<RequirementStatus>(urlFor(id, "/td"), {
      method: "PUT",
      body: JSON.stringify({ td_markdown: tdMarkdown }),
    }),
  listJobs: (id: string, signal?: AbortSignal) =>
    apiFetch<{ jobs: RequirementJob[] }>(urlFor(id, "/jobs"), { signal }),
  waitForJob: (id: string, jobId: string) => waitForRequirementJob(id, jobId),
  approve: (id: string, plan: DeliveryPlan) => post(id, "/approve", plan),
  dispatch: (id: string) => post(id, "/run"),
  revise: async (id: string) => {
    const response = await apiFetch<RequirementStatus | {job: RequirementJob; requirement_id: string}>(urlFor(id, "/revise"), {method: "POST"});
    if ("job" in response) {
      try { await waitDeploymentJob(response.job); }
      catch (cause) {
        try { return await apiFetch<RequirementStatus>(urlFor(response.requirement_id)); }
        catch { throw cause; }
      }
      return apiFetch<RequirementStatus>(urlFor(response.requirement_id));
    }
    return response;
  },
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
  submitIntegrationFeedback: async (
    id: string,
    description: string,
    logs = "",
    images?: File[],
    manual = false,
  ): Promise<RequirementStatus> => {
    let payload: RequirementStatus | { job?: RequirementJob; status?: RequirementStatus };
    if (images && images.length > 0) {
      const body = new FormData();
      body.set("description", description);
      if (logs.trim()) body.set("logs", logs.trim());
      images.forEach((img) => body.append("images", img));
      payload = await apiFetch(urlFor(id, `/integration/feedback?background=true&manual=${manual}`), {
        method: "POST",
        body,
      });
    } else {
      payload = await apiFetch(urlFor(id, `/integration/feedback?background=true&manual=${manual}`), {
        method: "POST",
        body: JSON.stringify({ description, logs }),
      });
    }
    if ("job" in payload && payload.job) {
      return waitForRequirementJob(id, payload.job.job_id);
    }
    return payload as RequirementStatus;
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
  saveProjectE2eConfig: (projectId: string, config: ProjectE2eConfig) =>
    apiFetch<BusinessProject>(
      `/api/business-projects/${encodeURIComponent(projectId)}/e2e-config`,
      {
        method: "PUT",
        body: JSON.stringify(config),
      },
    ),
  e2eOverview: (id: string, signal?: AbortSignal) =>
    apiFetch<E2eOverviewResponse>(urlFor(id, "/e2e"), { signal }),
  e2eRunDetail: (id: string, e2eRunId: string, signal?: AbortSignal) =>
    apiFetch<E2eRunDetailResponse>(urlFor(id, `/e2e/runs/${encodeURIComponent(e2eRunId)}`), { signal }),
  runE2e: (id: string, payload: RunE2ePayload) =>
    apiFetch<RunE2eResponse>(urlFor(id, "/e2e/run"), {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  cancelE2eRun: (id: string, e2eRunId: string) =>
    post(id, `/e2e/runs/${encodeURIComponent(e2eRunId)}/cancel`),
  confirmE2eRunEnvironment: (id: string, e2eRunId: string) =>
    post(id, `/e2e/runs/${encodeURIComponent(e2eRunId)}/confirm-environment`),
  waiveE2e: (id: string, reason: string) => post(id, "/e2e/waive", { reason }),
  revokeE2eWaiver: (id: string, waiverId: string) =>
    post(id, `/e2e/waivers/${encodeURIComponent(waiverId)}/revoke`),
  submitE2eFeedback: (id: string, e2eRunId: string, note = "") =>
    post(id, `/e2e/runs/${encodeURIComponent(e2eRunId)}/feedback`, note.trim() ? { note: note.trim() } : {}),
  e2eArtifactUrl: (id: string, e2eRunId: string, artifactPath: string) => {
    const encodedPath = artifactPath
      .replace(/^\/+/, "")
      .split("/")
      .map((seg) => encodeURIComponent(seg))
      .join("/");
    return urlFor(id, `/e2e/runs/${encodeURIComponent(e2eRunId)}/artifacts/${encodedPath}`);
  },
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
