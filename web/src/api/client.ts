export interface CapabilityMatrix {
  cli_name: string;
  cli_version: string;
  installed: boolean;
  authenticated: boolean;
  auth_detail: string;
  read_only_enforced: boolean;
  sandbox_error?: string | null;
  structured_output: boolean;
  session_resume: boolean;
  stream_progress: boolean;
  cost_telemetry: boolean;
  model_selection?: boolean;
  reasoning_effort?: boolean;
  mcp_scoping?: boolean;
}

export type RoleName =
  | "analyst"
  | "planner"
  | "coder"
  | "fixer"
  | "testgen"
  | "reviewer"
  | "auditor";

export type AgentName = "claude-code" | "codex" | "agy";
export type ReasoningEffort = "low" | "medium" | "high" | "xhigh";

export interface RoleConfigItem {
  cli?: AgentName | null;
  model?: string | null;
  reasoning_effort?: ReasoningEffort | null;
  prompt?: string | null;
  prompt_file?: string | null;
  rules?: string[];
  skills?: string[];
  inherit_skills?: boolean;
  resource_overrides?: Record<string, string[]>;
  timeout_sec?: number | null;
  max_budget_usd?: number | null;
}

export interface McpProviderConfigItem {
  transport: "stdio" | "http";
  categories: string[];
  operations: Record<string, { kind: "read" | "stateless" | "mutation" }>;
}

export interface AgentConfig {
  defaults: {
    cli: AgentName;
    model?: string | null;
    reasoning_effort?: ReasoningEffort | null;
    skills: string[];
  };
  roles: Partial<Record<RoleName, RoleConfigItem>>;
  skills?: {
    paths: string[];
    max_chars_per_skill: number;
    max_total_chars: number;
  };
  mcps?: Record<string, McpProviderConfigItem>;
}

export interface AgentOverrideConfig {
  defaults?: {
    cli?: AgentName | null;
    model?: string | null;
    reasoning_effort?: ReasoningEffort | null;
    skills?: string[] | null;
  };
  roles?: Partial<Record<RoleName, RoleConfigItem>>;
}

export interface RoleDiagnostic {
  role_name: RoleName;
  cli: string;
  model: string | null;
  reasoning_effort: string | null;
  prompt?: string | null;
  rules: string[];
  skills: string[];
  mcps: string[];
  source: "builtin" | "global" | "project" | "repo";
  field_sources: Record<string, string>;
  ready: boolean;
  warnings: string[];
  errors: string[];
}

export interface AvailableSkill {
  name: string;
  scope: string;
  description: string;
}

export interface GlobalRolesResponse {
  agent: AgentConfig;
  roles: RoleDiagnostic[];
  available_skills: AvailableSkill[];
  adapters?: CapabilityMatrix[];
}

export interface AuthState {
  auth_enabled: boolean;
  authenticated: boolean;
  username: string | null;
  csrf_token: string | null;
  deploy_mode: "local" | "server";
  instance_name: string;
  enable_self_pr: boolean;
  single_password_only?: boolean;
}

export interface RuntimeSandboxDiag {
  configured?: string;
  active_backend?: string;
  ready?: boolean;
  detail?: string;
  test_network_mode?: string;
}

export interface ConcurrencySlotDiag {
  limit: number;
  active: number;
  waiting: number;
}

export interface RuntimeConcurrencyDiag {
  profile?: string;
  runs?: ConcurrencySlotDiag;
  worktrees?: ConcurrencySlotDiag;
  e2e?: ConcurrencySlotDiag;
}

export interface RuntimeDiagnostic {
  system: string;
  python: string;
  repo_root: string;
  runner_path: string | null;
  browser_cache: string | null;
  tools: Record<string, Record<string, string | null>>;
  missing_commands: Record<string, string>;
  unsupported_commands?: Record<string, string>;
  sandbox?: RuntimeSandboxDiag;
  concurrency?: RuntimeConcurrencyDiag;
}

export interface DoctorSnapshot {
  project_id: string;
  project_name: string;
  git_ok: boolean;
  git_detail: string;
  runtime?: RuntimeDiagnostic | null;
  orig_branch: string | null;
  head_sha: string | null;
  adapters: CapabilityMatrix[];
  roles?: RoleDiagnostic[];
}

export interface StepState {
  run_id: string;
  cycle: number;
  step_key: string;
  stage: string;
  status: string;
  attempt: number;
  session_id: string | null;
  commit_sha: string | null;
  updated_at: string;
}

export interface InvocationRecord {
  invocation_id: string;
  step_key: string;
  task_id: string | null;
  role_name?: string;
  prompt_id?: string | null;
  attempt?: number;
  trigger_reason?: string;
  cli_name: string;
  cli_version: string;
  model?: string | null;
  reasoning_effort?: string | null;
  skills_used?: string[];
  mcps_used?: string[];
  mode: string;
  exit_reason: string;
  exit_code: number | null;
  duration_ms: number;
  input_tokens: number | null;
  output_tokens: number | null;
  cost_usd: number | null;
  error_summary: string | null;
}

export interface CostBreakdown {
  duration_ms: number;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
  invocation_count: number;
}

export interface RunSnapshot {
  configuration_versions?: Record<string, number>;
  requirement_id?: string | null;
  run_id: string;
  project_id: string;
  run_slug: string;
  title?: string;
  project_name?: string;
  planned_stages?: string[];
  entry_mode: string;
  hitl_mode: string;
  status: string;
  pause_reason: string | null;
  pause_context: Record<string, unknown>;
  current_cycle: number;
  current_stage: string;
  current_step: string;
  orig_branch: string;
  base_commit_sha: string;
  integration_branch: string;
  submitted_commit_sha: string | null;
  verified_commit_sha: string | null;
  cross_stage_rollbacks: number;
  cancel_requested_at: string | null;
  created_at: string;
  updated_at: string;
  lock: {
    locked: boolean;
    owner_pid: number | null;
    possibly_stuck: boolean;
    heartbeat_age_sec: number | null;
  };
  steps: StepState[];
  invocations: InvocationRecord[];
  cost: {
    total_duration_ms: number;
    total_input_tokens: number;
    total_output_tokens: number;
    total_cost_usd: number;
    invocation_count: number;
    by_role?: Record<string, CostBreakdown>;
    by_model?: Record<string, CostBreakdown>;
  };
  report_valid: boolean | null;
  report_validity_detail: string | null;
  artifacts_list: string[];
}

export interface DiffSnapshot {
  run_id: string;
  base_commit_sha: string;
  head_sha: string;
  changed_files: string[];
  unified_diff: string;
}

export interface ArtifactResponse {
  run_id: string;
  rel_path: string;
  content: string;
  editable: boolean;
  validation_errors: string[];
}

export interface QuestionOption {
  key: string;
  label: string;
  description: string;
}

export interface ClarificationQuestion {
  id: string;
  question: string;
  blocker: boolean;
  recommended_option: string | null;
  options: QuestionOption[];
}

export interface TaskDAGItem {
  id: string;
  title: string;
  objective: string;
  ac_refs: string[];
  expected_files: string[];
  depends_on: string[];
  wave: number | null;
}

export interface TaskDAGResponse {
  summary: string;
  tasks: TaskDAGItem[];
}

export interface FindingItem {
  id: string;
  severity: "Blocker" | "Critical" | "Major" | "Minor";
  file: string;
  line: number | null;
  title: string;
  description: string;
  suggestion: string;
  root_cause: string;
  status: "open" | "fixed" | "verified" | "waived";
  waiver_reason: string | null;
  fixed_in_commit: string | null;
  verified_in_round: number | null;
}

export interface FindingsResponse {
  summary: string;
  findings: FindingItem[];
}

export interface ACVerdictItem {
  ac_id: string;
  required: boolean;
  status: "Verified" | "Failed" | "Unverifiable";
  evidence_case_ids: string[];
  rationale: string;
  config_guidance?: string | null;
}

export interface FixTrailEntry {
  round: number;
  commit_sha: string;
  kind: "fix-squash" | "testgen-squash" | "rework-squash" | "manual-rescue";
  finding_ids: string[];
  rereview_passed: boolean | null;
}

export interface AcceptanceReportData {
  entry_mode: string;
  submitted_commit_sha: string;
  verified_commit_sha: string;
  fix_trail: FixTrailEntry[];
  verdicts: ACVerdictItem[];
  check_scope_line: string;
  result_line: string;
  passed: boolean;
  blocking_reasons: string[];
  config_guidance?: string | null;
}

export interface TestCaseEvidenceItem {
  id: string;
  name: string;
  status: "passed" | "failed" | "skipped" | "error";
  duration_ms: number;
  file?: string | null;
  assertion_summary: string;
}

export interface TestReportSummary {
  total: number;
  passed: number;
  failed: number;
  skipped: number;
  pass_rate: number;
  coverage_summary?: string | null;
}

export interface TestReportData {
  verified_commit_sha: string;
  command: string;
  exit_code: number;
  duration_ms: number;
  parse_mode: string;
  summary: TestReportSummary;
  cases: TestCaseEvidenceItem[];
  redacted_excerpt: string;
  e2e_status: "Passed" | "Failed" | "NotApplicable";
  e2e_summary: string;
}

export interface RunVerificationResponse {
  run_id: string;
  acceptance: AcceptanceReportData | null;
  test_report: TestReportData | null;
  findings: FindingsResponse | null;
  rules: Record<string, unknown> | null;
}

export interface SSEEvent {
  seq: number;
  ts: string;
  run_id: string;
  event_type: string;
  step_key: string | null;
  payload: Record<string, unknown>;
}


export type ManagedValue = string | string[] | number | null;

export interface ManagedScopeOption {
  id: string;
  label: string;
  kind: "shared" | "repo";
  repo_path?: string | null;
}

export interface ManagedConfigItem {
  target: string;
  group: "roles" | "steps" | "prompts";
  stage?: "stage2" | "stage3" | null;
  label: string;
  description: string;
  value_type: "string_list" | "int" | "float_nullable" | "text";
  unit?: string | null;
  min?: number | null;
  max?: number | null;
  default_value: ManagedValue;
  shared_value: ManagedValue;
  effective_value: ManagedValue;
  scope_override: ManagedValue;
  is_overridden: boolean;
  inherited_from: "scope" | "shared" | "default";
  source: "manual" | "review" | "default";
  review_id?: string | null;
  revision: number;
  updated_at?: string | null;
}

export interface ManagedConfigResponse {
  scope: string;
  scopes: ManagedScopeOption[];
  items: ManagedConfigItem[];
}

export interface ManagedChangeItem {
  target: string;
  value?: ManagedValue;
  reset?: boolean;
}

export interface ManagedHistoryEntry {
  revision: number;
  scope: string;
  target: string;
  value: ManagedValue;
  cleared: boolean;
  source: "manual" | "review";
  review_id?: string | null;
  created_at: string;
}

export interface ManagedHistoryResponse {
  scope: string;
  target: string;
  entries: ManagedHistoryEntry[];
}

export type StreamStatus = "connecting" | "connected" | "reconnecting" | "offline";

export class ApiError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

declare global {
  interface Window {
    __AF_TOKEN__?: string;
  }
}

let runtimeCsrfToken: string | null = null;
let unauthorizedHandler: (() => void) | null = null;

export function setCsrfToken(token: string | null): void {
  runtimeCsrfToken = token;
}

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

function getToken(): string {
  if (runtimeCsrfToken) return runtimeCsrfToken;
  if (window.__AF_TOKEN__) return window.__AF_TOKEN__;
  const meta = document.querySelector('meta[name="af-token"]');
  return meta?.getAttribute("content") ?? "";
}

export async function apiFetch<T>(url: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = {
    ...(init?.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
    ...(init?.headers as Record<string, string> | undefined),
  };
  if (init?.method && init.method !== "GET") {
    const tok = getToken();
    if (tok) headers["X-AF-Token"] = tok;
  }
  const resp = await fetch(url, { credentials: "same-origin", ...init, headers });
  if (!resp.ok) {
    if (resp.status === 401 && url !== "/api/auth/login" && unauthorizedHandler) {
      unauthorizedHandler();
    }
    const body = await resp.text();
    let detail = body;
    try {
      const payload: { detail?: unknown } = JSON.parse(body);
      if (typeof payload?.detail === "string") detail = payload.detail;
    } catch {
      // A proxy or server error can return a plain response body.
    }
    throw new ApiError(resp.status, detail || resp.statusText);
  }
  return resp.json() as Promise<T>;
}

export const api = {
  getAuthMe: async (signal?: AbortSignal): Promise<AuthState> => {
    const state = await apiFetch<AuthState>("/api/auth/me", { signal });
    setCsrfToken(state.csrf_token);
    return state;
  },
  login: async (username: string, password: string): Promise<AuthState> => {
    const state = await apiFetch<AuthState>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
    setCsrfToken(state.csrf_token);
    return state;
  },
  logout: async (): Promise<void> => {
    await apiFetch<{ ok: boolean }>("/api/auth/logout", { method: "POST" });
    setCsrfToken(null);
  },
  getDoctor: (signal?: AbortSignal) => apiFetch<DoctorSnapshot>("/api/doctor", { signal }),
  getGlobalRoles: (signal?: AbortSignal) =>
    apiFetch<GlobalRolesResponse>("/api/config/roles", { signal }),
  putGlobalRoles: (agent: AgentConfig) =>
    apiFetch<GlobalRolesResponse>("/api/config/roles", {
      method: "PUT",
      body: JSON.stringify(agent),
    }),
  getManagedConfig: (scope = "shared", signal?: AbortSignal) =>
    apiFetch<ManagedConfigResponse>(`/api/config/managed?scope=${encodeURIComponent(scope)}`, { signal }),
  putManagedConfig: (scope: string, items: ManagedChangeItem[]) =>
    apiFetch<ManagedConfigResponse>("/api/config/managed", {
      method: "PUT",
      body: JSON.stringify({ scope, items }),
    }),
  getManagedHistory: (target: string, scope = "shared", limit = 10) =>
    apiFetch<ManagedHistoryResponse>(
      `/api/config/managed/${encodePath(target)}/history?scope=${encodeURIComponent(scope)}&limit=${limit}`,
    ),
  restoreManagedTarget: (target: string, scope = "shared", revision: number | null = null) =>
    apiFetch<ManagedConfigResponse>(`/api/config/managed/${encodePath(target)}/restore`, {
      method: "POST",
      body: JSON.stringify({ scope, revision }),
    }),
  listRuns: (signal?: AbortSignal) => apiFetch<{ runs: RunSnapshot[] }>("/api/runs", { signal }),
  getRun: (runId: string, signal?: AbortSignal) =>
    apiFetch<RunSnapshot>(`/api/runs/${encodeURIComponent(runId)}`, { signal }),
  getArtifact: (runId: string, relPath: string, signal?: AbortSignal) =>
    apiFetch<ArtifactResponse>(`/api/runs/${encodeURIComponent(runId)}/artifacts/${encodePath(relPath)}`, { signal }),
  putArtifact: (runId: string, relPath: string, content: string) =>
    apiFetch<ArtifactResponse>(`/api/runs/${encodeURIComponent(runId)}/artifacts/${encodePath(relPath)}`, {
      method: "PUT",
      body: JSON.stringify({ content }),
    }),
  getDiff: (runId: string, includeRunArtifacts: boolean, signal?: AbortSignal) =>
    apiFetch<DiffSnapshot>(
      `/api/runs/${encodeURIComponent(runId)}/diff?include_run_artifacts=${includeRunArtifacts}`, { signal },
    ),
  getQuestions: (runId: string, signal?: AbortSignal) =>
    apiFetch<{ questions: ClarificationQuestion[] }>(`/api/runs/${encodeURIComponent(runId)}/questions`, { signal }),
  getTasksDag: (runId: string, signal?: AbortSignal) =>
    apiFetch<TaskDAGResponse>(`/api/runs/${encodeURIComponent(runId)}/tasks`, { signal }),
  getFindings: (runId: string, signal?: AbortSignal) =>
    apiFetch<FindingsResponse>(`/api/runs/${encodeURIComponent(runId)}/findings`, { signal }),
  submitClarify: (
    runId: string,
    answers: { question_id: string; selected_option: string; rationale?: string }[],
    images?: File[],
  ) => {
    if (images && images.length > 0) {
      const body = new FormData();
      body.set("payload", JSON.stringify({ answers }));
      images.forEach((img) => body.append("images", img));
      return apiFetch(`/api/runs/${encodeURIComponent(runId)}/clarify`, { method: "POST", body });
    }
    return apiFetch(`/api/runs/${encodeURIComponent(runId)}/clarify`, {
      method: "POST",
      body: JSON.stringify({ answers }),
    });
  },
  approve: (runId: string) => apiFetch(`/api/runs/${encodeURIComponent(runId)}/approve`, { method: "POST" }),
  reject: (runId: string, feedback: string, images?: File[]) => {
    if (images && images.length > 0) {
      const body = new FormData();
      body.set("feedback", feedback);
      images.forEach((img) => body.append("images", img));
      return apiFetch(`/api/runs/${encodeURIComponent(runId)}/reject`, { method: "POST", body });
    }
    return apiFetch(`/api/runs/${encodeURIComponent(runId)}/reject`, {
      method: "POST",
      body: JSON.stringify({ feedback }),
    });
  },
  resume: (runId: string) => apiFetch(`/api/runs/${encodeURIComponent(runId)}/resume`, { method: "POST" }),
  reverify: (runId: string) => apiFetch(`/api/runs/${encodeURIComponent(runId)}/reverify`, { method: "POST" }),
  cancel: (runId: string) => apiFetch(`/api/runs/${encodeURIComponent(runId)}/cancel`, { method: "POST" }),
  waiveFinding: (runId: string, fndId: string, waiver_reason: string) =>
    apiFetch(`/api/runs/${encodeURIComponent(runId)}/findings/${encodeURIComponent(fndId)}/waive`, {
      method: "POST",
      body: JSON.stringify({ waiver_reason }),
    }),
  getVerification: (runId: string, signal?: AbortSignal) =>
    apiFetch<RunVerificationResponse>(`/api/runs/${encodeURIComponent(runId)}/verification`, { signal }),
  subscribeEvents: (
    runId: string,
    afterSeq: number,
    onEvent: (event: SSEEvent) => void,
    onStatus: (status: StreamStatus) => void,
  ): EventSource => {
    const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events?envelope=true&after_seq=${afterSeq}`);
    es.onopen = () => onStatus("connected");
    es.onerror = () => onStatus(es.readyState === EventSource.CLOSED ? "offline" : "reconnecting");
    const receive = (message: MessageEvent<string>) => {
      try {
        const event = JSON.parse(message.data) as SSEEvent;
        if (event?.run_id === runId && Number.isSafeInteger(event.seq)) onEvent(event);
      } catch {
        // Ignore malformed events.
      }
    };
    es.onmessage = receive;
    // Older servers stream each event under its own name.
    for (const name of [
      "run.event",
      "run.created",
      "run.paused_hitl",
      "run.escalated",
      "run.completed",
      "run.canceled",
      "run.cancel_requested",
      "run.cancel_pending_cleanup",
      "stage.started",
      "stage.completed",
      "wave.started",
      "wave.completed",
      "wave.failed",
      "task.merged",
      "invocation.started",
      "invocation.progress",
      "invocation.finished",
      "invocation.session_captured",
      "reconcile.merge_recovered",
      "run.cross_stage_rollback",
      "step.updated",
      "stage3.final_approval_stale",
    ]) {
      es.addEventListener(name, receive);
    }
    return es;
  },
};

function encodePath(path: string): string {
  return path.split("/").map(encodeURIComponent).join("/");
}
