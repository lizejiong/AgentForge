import { apiFetch } from "./client";
import type { RequirementStatus } from "./requirements";

export type Classification = "public" | "internal" | "restricted";
export type CredentialInput = Record<string, Record<string, string>>;
export type DocRef = { resource_id?: string; doc_id?: string; doc_url?: string };

export interface ExternalReference {
  resource_id: string;
  provider_id: string;
  doc_id: string;
  doc_version: string;
  title: string;
  stale: boolean;
  observed_at: string;
  verification_status: "unverified" | "verified_match" | "drift_detected";
  verified_against: string;
}

export interface TargetBinding {
  physical_target_key: string;
  params: Record<string, string>;
  approval_policy: "hitl" | "auto_low_risk";
  isolation_mode: "isolated" | "shared_lease";
}

export interface PublicationPolicy {
  enabled: boolean;
  data_classification: Classification;
  destination_acl: string;
  allow_full_td: boolean;
  allow_external_change_details: boolean;
  allow_on_spec_frozen: boolean;
  allow_on_delivery_accepted: boolean;
}

export interface ResourceBinding {
  resource_id: string;
  provider_id: string;
  category: string;
  description: string;
  allowed_operations: string[] | null;
  test: TargetBinding | null;
  prod: TargetBinding | null;
  publication: PublicationPolicy | null;
}

export interface ExternalGovernance {
  resources: Record<string, ResourceBinding>;
  prod_ticket_trigger: "on_pr_opened" | "on_pr_merged";
  agent_env_allowlist: string[];
}

export interface Provider {
  categories: string[];
  operations: Record<string, "read" | "stateless" | "mutation">;
  transport: "stdio" | "http";
  supports_lease: boolean;
  credential_inputs: Record<string, string[]>;
}

export interface ExternalPlan {
  plan_record_id: string;
  resource_id: string;
  provider_id: string;
  candidate_head_sha: string;
  physical_target_key: string;
  expected_version: string;
  diff_json: string;
  static_checks_json: string;
  risk_level: string;
  approval_status: string;
}

export interface ExternalRun {
  plans: ExternalPlan[];
  executions: { apply_record_id: string; resource_id: string; status: string; after_version: string | null }[];
  action: string;
  approval_digest: string;
  credential_inputs: Record<string, string[]>;
  observations: { resource_id: string; summary: string; expected_version: string | null; observed_version: string | null }[];
}

export interface ProductionPlan {
  prod_change_id: string;
  resource_id: string;
  provider_id: string;
  revision: number;
  status: string;
  expected_version: string;
  approval_digest: string;
  diff_json: string;
  ticket_id: string | null;
  ticket_url: string | null;
  ticket_status: string | null;
  revise_disposition: string | null;
}

export interface ProductionState {
  configured: boolean;
  eligible: boolean;
  issues: string[];
  plans: ProductionPlan[];
  credential_inputs?: Record<string, string[]>;
  previous_tickets: ProductionPlan[];
}

export interface Publication {
  pub_id: string;
  destination_id: string;
  pub_version: number;
  status: string;
  external_url: string | null;
  payload_markdown: string;
  last_error: string | null;
}

const path = encodeURIComponent;
const req = (id: string) => "/api/requirements/" + path(id);
const changes = (id: string) => "/api/runs/" + path(id) + "/external-changes";
const res = (id: string) => "/api/projects/" + path(id) + "/external-resources";
const body = (value: unknown, method = "POST") => ({ method, body: JSON.stringify(value) });

export const externalApi = {
  providers: () => apiFetch<Record<string, Provider>>("/api/external/providers"),
  resources: (id: string) => apiFetch<ExternalGovernance>(res(id)),
  saveResources: (id: string, config: ExternalGovernance) => apiFetch<ExternalGovernance>(res(id), body(config, "PUT")),
  probe: (id: string, resource: string) => apiFetch<{ ok: boolean; current_version?: string }>(res(id) + "/" + path(resource) + "/probe", body({})),
  run: (id: string) => apiFetch<ExternalRun>(changes(id)),
  decide: (id: string, action: "approve" | "reject" | "retry", digest: string, feedback: string, secrets: CredentialInput) =>
    apiFetch(changes(id) + "/" + action, body({ approval_digest: digest, feedback, ephemeral_secrets: secrets })),
  prod: (id: string) => apiFetch<ProductionState>(req(id) + "/prod-changes"),
  prodPlan: (id: string, secrets: CredentialInput) =>
    apiFetch<ProductionState>(req(id) + "/prod-changes/plan", body({ ephemeral_secrets: secrets })),
  prodSubmit: (id: string, row: ProductionPlan, secrets: CredentialInput) =>
    apiFetch<ProductionPlan>(req(id) + "/prod-changes/submit", body({
      plan_id: row.prod_change_id, approval_digest: row.approval_digest, ephemeral_secrets: secrets,
    })),
  disposition: (id: string, row: ProductionPlan, disposition: string) =>
    apiFetch(req(id) + "/prod-changes/" + path(row.prod_change_id) + "/disposition", body({ disposition })),
  publications: (id: string) => apiFetch<Publication[]>(req(id) + "/publications"),
  retryPublication: (id: string, pub: string) =>
    apiFetch<Publication[]>(req(id) + "/publications/" + path(pub) + "/retry", body({})),
  confirm: (id: string, cid: string, decision: string) =>
    apiFetch<RequirementStatus>(req(id) + "/clarifications/" + path(cid) + "/confirm", body({ decision })),
  saveLinks: (id: string, refs: DocRef[]) =>
    apiFetch<RequirementStatus>(req(id) + "/external-references", body({ external_doc_refs: refs }, "PUT")),
};

export function parseDocRefs(text: string): DocRef[] {
  return text.split("\n").map((line) => line.trim()).filter(Boolean).map((line) => {
    const [left, right] = line.split(/\s+/, 2);
    const value = right ?? left;
    return { ...(right ? { resource_id: left } : {}), ...(/^https?:\/\//i.test(value) ? { doc_url: value } : { doc_id: value }) };
  });
}
