"""Requirements, frozen plans and evidence shared by the CLI and console."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
RequirementID = Annotated[str, StringConstraints(pattern=r"^REQ-[A-Za-z0-9][A-Za-z0-9._-]*$")]
AcceptanceID = Annotated[str, StringConstraints(pattern=r"^AC-[A-Za-z0-9][A-Za-z0-9._-]*$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Repository(BaseModel):
    repo_id: Identifier
    path: Path
    base_ref: Text = "HEAD"
    description: str = ""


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


RequirementEntryMode = Literal["standard", "lite", "manual", "verify"]


class CandidateRequest(BaseModel):
    repo_id: Identifier
    base_ref: Text | None = None
    target_ref: Text | None = None
    role: Literal["suggest", "write", "reference"] = "suggest"


class Candidate(CandidateRequest):
    base_ref: Text
    base_commit_sha: str
    target_ref: Text | None = None
    target_commit_sha: str | None = None
    path: Path
    description: str = ""


class RequirementRequest(BaseModel):
    project_id: Identifier
    title: Text
    description: str = ""
    entry_mode: RequirementEntryMode = "standard"
    manual_spec_text: str = ""
    authority: Literal["approved", "draft"] = "draft"
    hitl_mode: Literal["standard", "auto"] = "standard"
    candidates: list[CandidateRequest] = Field(default_factory=list)
    integration_preset_ids: list[Identifier] = Field(default_factory=list)


class SourceBlock(BaseModel):
    ref: str
    text: str


class SourceDocument(BaseModel):
    source_id: str
    name: str
    sha256: str
    blocks: list[SourceBlock]
    notes: list[str] = Field(default_factory=list)


class PlannedRepository(BaseModel):
    repo_id: Identifier
    role: Literal["write", "reference"]
    scope: Text


class RequirementItem(BaseModel):
    id: RequirementID
    description: Text
    source_refs: list[str] = Field(min_length=1)


class AcceptanceItem(BaseModel):
    id: AcceptanceID
    description: Text
    req_ids: list[RequirementID] = Field(min_length=1)
    source_refs: list[str] = Field(min_length=1)
    repo_ids: list[Identifier] = Field(min_length=1)
    scope: Literal["repository", "integration"]
    required: bool = True
    command: str = ""


class Contract(BaseModel):
    id: Identifier
    repo_ids: list[Identifier] = Field(min_length=1)
    content: Text


class RepositoryDependency(BaseModel):
    producer: Identifier
    consumer: Identifier
    needs: Literal["contract", "verified_commit"]
    contract_id: Identifier | None = None


class Clarification(BaseModel):
    question: Text
    decision: str = ""


class DeliveryPlan(BaseModel):
    repositories: list[PlannedRepository] = Field(min_length=1)
    requirements: list[RequirementItem] = Field(min_length=1)
    acceptance: list[AcceptanceItem] = Field(min_length=1)
    contracts: list[Contract] = Field(default_factory=list)
    dependencies: list[RepositoryDependency] = Field(default_factory=list)
    clarifications: list[Clarification] = Field(default_factory=list)


class IntegrationEvidence(BaseModel):
    ac_id: AcceptanceID
    versions: dict[Identifier, str]
    passed: bool
    details: Text


class EvidenceRecord(IntegrationEvidence):
    origin: Literal["automatic", "external"]
    recorded_at: str


class RequirementRecord(RequirementRequest):
    requirement_id: str
    created_at: str
    candidates: list[Candidate]
    sources: list[SourceDocument]
    primary_source_id: str | None = None
    version: int = 1
    previous_requirement_id: str | None = None
    plan: DeliveryPlan | None = None
    approved_at: str | None = None
    run_ids: dict[str, str] = Field(default_factory=dict)
    evidence: dict[str, EvidenceRecord] = Field(default_factory=dict)
    dispatch_error: str | None = None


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
    repositories: list[RepositoryProgress]
    integration: list[IntegrationProgress]


class RequirementSummary(BaseModel):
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
