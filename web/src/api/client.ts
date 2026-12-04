export interface CapabilityMatrix {
  cli_name: string;
  cli_version: string;
  installed: boolean;
  authenticated: boolean;
  auth_detail: string;
  read_only_enforced: boolean;
  structured_output: boolean;
  session_resume: boolean;
  stream_progress: boolean;
  cost_telemetry: boolean;
}

export interface DoctorSnapshot {
  project_id: string;
  project_name: string;
  git_ok: boolean;
  git_detail: string;
  orig_branch: string | null;
  head_sha: string | null;
  adapters: CapabilityMatrix[];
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
  cli_name: string;
  cli_version: string;
  mode: string;
  exit_reason: string;
  exit_code: number | null;
  duration_ms: number;
  input_tokens: number | null;
  output_tokens: number | null;
  cost_usd: number | null;
  error_summary: string | null;
}

export interface RunSnapshot {
  run_id: string;
  project_id: string;
  run_slug: string;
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

export interface SSEEvent {
  seq: number;
  ts: string;
  run_id: string;
  event_type: string;
  step_key: string | null;
  payload: Record<string, unknown>;
}

declare global {
  interface Window {
    __AF_TOKEN__?: string;
  }
}

function getToken(): string {
  if (window.__AF_TOKEN__) return window.__AF_TOKEN__;
  const meta = document.querySelector('meta[name="af-token"]');
  return meta?.getAttribute("content") ?? "";
}

async function apiFetch<T>(url: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(init?.headers as Record<string, string> | undefined),
  };
  if (init?.method && init.method !== "GET") {
    headers["X-AF-Token"] = getToken();
  }
  const resp = await fetch(url, { ...init, headers });
  if (!resp.ok) {
    const body = await resp.text();
    throw new Error(`HTTP ${resp.status}: ${body}`);
  }
  return resp.json() as Promise<T>;
}

export const api = {
  getDoctor: () => apiFetch<DoctorSnapshot>("/api/doctor"),
  listRuns: () => apiFetch<{ runs: RunSnapshot[] }>("/api/runs"),
  getRun: (runId: string) => apiFetch<RunSnapshot>(`/api/runs/${encodeURIComponent(runId)}`),
  createRun: (payload: {
    project_id: string;
    entry_mode: string;
    hitl_mode: string;
    requirement_text: string;
    manual_spec_text?: string;
    base_ref?: string;
  }) =>
    apiFetch<RunSnapshot>("/api/runs", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  getArtifact: (runId: string, relPath: string) =>
    apiFetch<ArtifactResponse>(`/api/runs/${encodeURIComponent(runId)}/artifacts/${relPath}`),
  putArtifact: (runId: string, relPath: string, content: string) =>
    apiFetch<ArtifactResponse>(`/api/runs/${encodeURIComponent(runId)}/artifacts/${relPath}`, {
      method: "PUT",
      body: JSON.stringify({ content }),
    }),
  getDiff: (runId: string) => apiFetch<DiffSnapshot>(`/api/runs/${encodeURIComponent(runId)}/diff`),
  getQuestions: (runId: string) =>
    apiFetch<{ questions: ClarificationQuestion[] }>(`/api/runs/${encodeURIComponent(runId)}/questions`),
  getTasksDag: (runId: string) =>
    apiFetch<TaskDAGResponse>(`/api/runs/${encodeURIComponent(runId)}/tasks`),
  getFindings: (runId: string) =>
    apiFetch<FindingsResponse>(`/api/runs/${encodeURIComponent(runId)}/findings`),
  submitClarify: (runId: string, answers: { question_id: string; selected_option: string; rationale?: string }[]) =>
    apiFetch(`/api/runs/${encodeURIComponent(runId)}/clarify`, {
      method: "POST",
      body: JSON.stringify({ answers }),
    }),
  approve: (runId: string) => apiFetch(`/api/runs/${encodeURIComponent(runId)}/approve`, { method: "POST" }),
  reject: (runId: string, feedback: string) =>
    apiFetch(`/api/runs/${encodeURIComponent(runId)}/reject`, {
      method: "POST",
      body: JSON.stringify({ feedback }),
    }),
  resume: (runId: string) => apiFetch(`/api/runs/${encodeURIComponent(runId)}/resume`, { method: "POST" }),
  cancel: (runId: string) => apiFetch(`/api/runs/${encodeURIComponent(runId)}/cancel`, { method: "POST" }),
  waiveFinding: (runId: string, fndId: string, waiver_reason: string) =>
    apiFetch(`/api/runs/${encodeURIComponent(runId)}/findings/${encodeURIComponent(fndId)}/waive`, {
      method: "POST",
      body: JSON.stringify({ waiver_reason }),
    }),
  subscribeEvents: (runId: string, onEvent: (ev: SSEEvent) => void): EventSource => {
    const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events`);
    es.onmessage = (e) => {
      try {
        onEvent(JSON.parse(e.data) as SSEEvent);
      } catch {
        // ignore malformed keepalive
      }
    };
    const knownTypes = [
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
      "reconcile.merge_recovered",
    ];
    for (const t of knownTypes) {
      es.addEventListener(t, (e: MessageEvent) => {
        try {
          onEvent(JSON.parse(e.data) as SSEEvent);
        } catch {
          // ignore
        }
      });
    }
    return es;
  },
};
