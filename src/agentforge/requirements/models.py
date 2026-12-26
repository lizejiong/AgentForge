"""Requirements, unified enterprise PRD plans, and evidence shared by CLI and console."""

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_serializer

from agentforge.config.argv import Argv
from agentforge.config.build_profile import BuildProfile, FrozenBuild
from agentforge.config.external import DataClassification, ProjectExternalGovernanceConfig
from agentforge.config.schema import AgentOverrideConfig
from agentforge.contracts.external import (
    ClarificationDecisionAudit,
    ExternalDocRefInput,
    ExternalDriftEvidence,
    ExternalReference,
    ExternalStateObservation,
)
from agentforge.e2e.config import ProjectE2eConfig
from agentforge.e2e.models import E2eAcceptanceSnapshot, E2eAcceptanceSummary, E2eTestPlan

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
RequirementID = Annotated[str, StringConstraints(pattern=r"^REQ-[A-Za-z0-9][A-Za-z0-9._-]*$")]
AcceptanceID = Annotated[str, StringConstraints(pattern=r"^AC-[A-Za-z0-9][A-Za-z0-9._-]*$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Repository(BaseModel):
    build_profile: BuildProfile | None = None
    repo_id: Identifier
    path: Path
    base_ref: Text = "HEAD"
    description: str = ""
    source_mode: Literal["local", "managed"] = "local"
    managed_repo_id: Identifier | None = None
    remote: str | None = None


class IntegrationPreset(BaseModel):
    id: Identifier
    name: Text
    command: Text
    repo_ids: list[Identifier] = Field(default_factory=list)
    description: str = ""


class BusinessProject(BaseModel):
    project_id: Identifier
    name: Text
    repositories: list[Repository] = Field(default_factory=list)
    integration_presets: list[IntegrationPreset] = Field(default_factory=list)
    agent: AgentOverrideConfig | None = None
    e2e_config: ProjectE2eConfig | None = None
    external_resources: ProjectExternalGovernanceConfig = Field(default_factory=ProjectExternalGovernanceConfig)

    @field_serializer("agent")
    def _serialize_agent(self, value: AgentOverrideConfig | None) -> dict[str, Any] | None:
        if value is None:
            return None
        d = value.to_merge_dict()
        return d or None


RequirementEntryMode = Literal["standard", "lite", "verify"]


class CandidateRequest(BaseModel):
    repo_id: Identifier
    base_ref: Text | None = None
    target_ref: Text | None = None
    expected_base_commit_sha: Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")] | None = None
    expected_target_commit_sha: Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")] | None = None
    role: Literal["suggest", "write", "reference"] = "suggest"


class Candidate(CandidateRequest):
    base_ref: Text
    base_commit_sha: str
    target_ref: Text | None = None
    target_commit_sha: str | None = None
    path: Path
    description: str = ""
    source_mode: Literal["local", "managed"] = "local"
    managed_repo_id: Identifier | None = None
    remote: str | None = None
    fetched_at: str | None = None


class RequirementRequest(BaseModel):
    project_id: Identifier
    title: Text
    description: str = ""
    entry_mode: RequirementEntryMode = "standard"
    hitl_mode: Literal["standard", "auto"] = "standard"
    candidates: list[CandidateRequest] = Field(default_factory=list)
    integration_preset_ids: list[Identifier] = Field(default_factory=list)
    external_doc_refs: list[ExternalDocRefInput] = Field(default_factory=list, max_length=12)
    data_classification: DataClassification = "internal"


class SourceDocument(BaseModel):
    source_id: str
    name: str
    kind: Literal["text", "image"] = "text"
    media_type: str = "text/plain"
    sha256: str
    content: str = ""
    notes: list[str] = Field(default_factory=list)


class PlannedRepository(BaseModel):
    repo_id: Identifier
    role: Literal["write", "reference"]
    scope: Text


class RequirementItem(BaseModel):
    id: RequirementID
    title: Text
    description: Text
    repo_ids: list[Identifier] = Field(min_length=1)


class AcceptanceItem(BaseModel):
    id: AcceptanceID
    description: Text
    req_ids: list[RequirementID] = Field(min_length=1)
    repo_ids: list[Identifier] = Field(min_length=1)
    scope: Literal["repository", "integration"]
    required: bool = True
    command: Argv | None = None


class Contract(BaseModel):
    id: Identifier
    repo_ids: list[Identifier] = Field(min_length=1)
    content: Text


class RepositoryDependency(BaseModel):
    """Strict execution ordering: consumer waits for producer's verified commit."""

    producer: Identifier
    consumer: Identifier


class Clarification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = ""
    category: Literal["ambiguity", "source_conflict"] = "ambiguity"
    conflict_sources: list[str] = Field(default_factory=list)
    question: Text
    recommended: str = ""
    decision: str = ""
    decision_audit: ClarificationDecisionAudit | None = None


class DeliveryPlan(BaseModel):
    """Canonical structured model rendered into the unified enterprise multi-repo PRD."""

    goal: Text
    non_goals: list[str] = Field(default_factory=list)
    repositories: list[PlannedRepository] = Field(min_length=1)
    requirements: list[RequirementItem] = Field(min_length=1)
    acceptance: list[AcceptanceItem] = Field(min_length=1)
    contracts: list[Contract] = Field(default_factory=list)
    dependencies: list[RepositoryDependency] = Field(default_factory=list)
    clarifications: list[Clarification] = Field(default_factory=list)
    e2e_test_plan: E2eTestPlan | None = None
    external_references: list[ExternalReference] = Field(default_factory=list)


class EvidenceAttachment(BaseModel):
    attachment_id: str
    name: str
    media_type: str = "image/png"
    sha256: str


class IntegrationEvidence(BaseModel):
    ac_id: AcceptanceID
    versions: dict[Identifier, str]
    passed: bool
    details: Text


class EvidenceRecord(IntegrationEvidence):
    origin: Literal["automatic", "external"]
    recorded_at: str
    attachments: list[EvidenceAttachment] = Field(default_factory=list)


class IntegrationRepoFixPlan(BaseModel):
    repo_id: Identifier
    action: Literal["fix", "no_change"] = "fix"
    summary: Text
    instructions: str = ""


class IntegrationTriagePayload(BaseModel):
    external_drift: list[ExternalDriftEvidence] = Field(default_factory=list)
    """Structured cross-repo root-cause diagnosis produced from user integration feedback."""

    root_cause_summary: Text
    classification: Literal["single_repo", "multi_repo", "contract_or_spec", "environment"]
    affected_repos: list[Identifier] = Field(default_factory=list)
    fix_plans: list[IntegrationRepoFixPlan] = Field(default_factory=list)
    recommended_next_step: Text


class IntegrationFeedbackRecord(BaseModel):
    feedback_id: str
    source: Literal["manual", "integration", "e2e"] = "integration"
    e2e_run_id: str | None = None
    e2e_snapshot: E2eAcceptanceSnapshot | None = None
    versions: dict[str, str] = Field(default_factory=dict)
    description: Text
    logs: str = ""
    attachments: list[EvidenceAttachment] = Field(default_factory=list)
    created_at: str
    triage: IntegrationTriagePayload | None = None
    triaged_at: str | None = None
    triage_error: str | None = None
    status: Literal["triaged", "dispatched", "resolved", "dismissed"] = "triaged"
    dispatched_repos: list[str] = Field(default_factory=list)
    dispatched_at: str | None = None


class IntegrationApprovalRecord(BaseModel):
    versions: dict[str, str] = Field(default_factory=dict)
    note: str = ""
    approved_at: str


class IntegrationReviewState(BaseModel):
    approval: IntegrationApprovalRecord | None = None
    feedbacks: list[IntegrationFeedbackRecord] = Field(default_factory=list)


class CrossRepoIntegrationSummary(BaseModel):
    required: bool = False
    ready: bool = False
    status: Literal[
        "not_applicable",
        "waiting_repos",
        "pending",
        "stale",
        "passed",
        "issue_open",
        "fixing",
    ] = "not_applicable"
    expected_versions: dict[str, str] = Field(default_factory=dict)
    repo_branches: dict[str, str] = Field(default_factory=dict)
    approval: IntegrationApprovalRecord | None = None
    feedbacks: list[IntegrationFeedbackRecord] = Field(default_factory=list)


class RepositoryDelivery(BaseModel):
    mode: Literal["merge", "squash", "pr"]
    target_branch: str
    source_branch: str
    commit_sha: str = ""
    head_commit_sha: str = ""
    remote: str = ""
    provider: str = ""
    state: str = ""
    pr_url: str = ""
    pr_number: int | None = None
    draft: bool = False
    delivered_at: str


class RequirementRecord(RequirementRequest):
    builds: dict[str, FrozenBuild] = Field(default_factory=dict)
    lineage_id: str = ""
    requirement_id: str
    request_digest: str | None = None
    created_at: str
    candidates: list[Candidate]
    sources: list[SourceDocument]
    version: int = 1
    previous_requirement_id: str | None = None
    plan: DeliveryPlan | None = None
    td_markdown: str = ""
    approved_at: str | None = None
    run_ids: dict[str, str] = Field(default_factory=dict)
    evidence: dict[str, EvidenceRecord] = Field(default_factory=dict)
    integration_review: IntegrationReviewState = Field(default_factory=IntegrationReviewState)
    deliveries: dict[str, RepositoryDelivery] = Field(default_factory=dict)
    pending_deliveries: dict[str, RepositoryDelivery] = Field(default_factory=dict)
    dispatch_error: str | None = None
    e2e_snapshot_revision: int = Field(default=1, ge=1)
    external_test_baseline: dict[str, ExternalStateObservation] = Field(default_factory=dict)
    external_drift: list[ExternalDriftEvidence] = Field(default_factory=list)


class RepositoryProgress(BaseModel):
    repo_id: str
    run_id: str | None = None
    status: str
    branch: str | None = None
    verified_commit_sha: str | None = None
    current_stage: str | None = None
    current_step: str | None = None
    pause_kind: str | None = None
    detail: str = ""


class IntegrationProgress(BaseModel):
    ac_id: str
    status: Literal["pending", "stale", "passed", "failed"]
    expected_versions: dict[str, str] = Field(default_factory=dict)
    evidence: EvidenceRecord | None = None


RequirementLifecycleStatus = Literal[
    "draft", "ready", "running", "waiting", "blocked", "integration", "retest", "accepted"
]


class RequirementStatus(BaseModel):
    requirement: RequirementRecord
    status: RequirementLifecycleStatus
    prd_markdown: str = ""
    repositories: list[RepositoryProgress]
    integration: list[IntegrationProgress]
    cross_repo_integration: CrossRepoIntegrationSummary = Field(
        default_factory=CrossRepoIntegrationSummary
    )
    e2e_acceptance: E2eAcceptanceSummary = Field(
        default_factory=lambda: E2eAcceptanceSummary(
            enabled=False, ready=False, status="not_applicable"
        )
    )


class RequirementSummary(BaseModel):
    tasks: list[RepositoryProgress] = Field(default_factory=list)
    requirement_id: str
    title: str
    project_id: str
    project_name: str = ""
    entry_mode: RequirementEntryMode = "standard"
    version: int
    created_at: str
    approved_at: str | None = None
    status: RequirementLifecycleStatus
    current_stage: Literal["stage1", "stage2", "stage3"]
    stage_states: dict[str, str] = Field(default_factory=dict)
    next_action: str = ""
    repo_ids: list[str] = Field(default_factory=list)
    writable_count: int = 0
    run_ids: dict[str, str] = Field(default_factory=dict)
    e2e_status: str = "not_applicable"
