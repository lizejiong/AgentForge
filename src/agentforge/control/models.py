"""Control-plane DTOs (strictly logical identifiers, zero host absolute paths)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

from agentforge.adapters.base import CapabilityMatrix
from agentforge.config.build_profile import FrozenBuild
from agentforge.config.external import ProjectExternalGovernanceConfig
from agentforge.kernel.store import StepStateRecord


class RunRequest(BaseModel):
    project_id: str
    entry_mode: Literal["lite", "manual", "verify"] = "lite"
    hitl_mode: Literal["standard", "auto"] | None = None
    requirement_text: str = ""
    manual_spec_text: str = ""
    base_ref: str | None = None
    include_stage3: bool = True
    slug_hint: str | None = None


@dataclass(frozen=True)
class FrozenRunSpec:
    """Repository-specific input from a requirement across all unified entry modes."""

    requirement_id: str
    version: int
    run_id: str
    base_ref: str
    base_commit_sha: str
    entry_mode: Literal["requirement", "lite", "manual", "verify"] = "requirement"
    build: FrozenBuild | None = None
    branch_start_sha: str | None = None
    submitted_commit_sha: str | None = None
    prd: str = ""
    td: str = ""
    context: str = ""
    provenance: str = ""
    required_acs: list[str] = field(default_factory=list)
    optional_acs: list[str] = field(default_factory=list)
    reference_paths: dict[str, str] = field(default_factory=dict)
    image_paths: list[str] = field(default_factory=list)
    project_agent_override: dict[str, Any] | None = None
    external_resources: ProjectExternalGovernanceConfig | None = None
    external_hub_root: str = ""
    external_req_ids: list[str] = field(default_factory=list)
    external_ac_ids: list[str] = field(default_factory=list)


class ClarifyAnswer(BaseModel):
    question_id: str
    selected_option: str
    rationale: str = ""


class ClarifySubmission(BaseModel):
    answers: list[ClarifyAnswer] = Field(default_factory=list)


class RejectRequest(BaseModel):
    feedback: str = ""


class WaiveFindingRequest(BaseModel):
    waiver_reason: str


class LockStatusDTO(BaseModel):
    locked: bool
    owner_pid: int | None = None
    possibly_stuck: bool = False
    heartbeat_age_sec: float | None = None


class CostBreakdownDTO(BaseModel):
    duration_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    invocation_count: int = 0


class CostSummaryDTO(BaseModel):
    total_duration_ms: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cost_usd: float = 0.0
    invocation_count: int = 0
    by_role: dict[str, CostBreakdownDTO] = Field(default_factory=dict)
    by_model: dict[str, CostBreakdownDTO] = Field(default_factory=dict)


class RunSnapshot(BaseModel):
    run_id: str
    project_id: str
    run_slug: str
    title: str = ""
    project_name: str = ""
    planned_stages: list[str] = Field(default_factory=list)
    entry_mode: str
    hitl_mode: str
    status: str
    pause_reason: str | None = None
    pause_context: dict[str, Any] = Field(default_factory=dict)
    current_cycle: int
    current_stage: str
    current_step: str
    orig_branch: str
    base_commit_sha: str
    integration_branch: str
    submitted_commit_sha: str | None = None
    verified_commit_sha: str | None = None
    cross_stage_rollbacks: int = 0
    cancel_requested_at: str | None = None
    created_at: str
    updated_at: str
    lock: LockStatusDTO
    steps: list[StepStateRecord] = Field(default_factory=list)
    invocations: list[dict[str, Any]] = Field(default_factory=list)
    cost: CostSummaryDTO = Field(default_factory=CostSummaryDTO)
    report_valid: bool | None = None
    report_validity_detail: str | None = None
    artifacts_list: list[str] = Field(default_factory=list)
    configuration_versions: dict[str, int] = Field(default_factory=dict)
    requirement_id: str | None = None


class RoleDiagnosticDTO(BaseModel):
    role_name: str
    cli: str
    model: str | None = None
    reasoning_effort: str | None = None
    prompt: str | None = None
    rules: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    mcps: list[str] = Field(default_factory=list)
    source: str = "builtin"
    field_sources: dict[str, str] = Field(default_factory=dict)
    ready: bool = True
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class RuntimeDiagnostic(BaseModel):
    system: str
    python: str
    repo_root: str
    runner_path: str | None
    browser_cache: str | None
    tools: dict[str, dict[str, str | None]]
    missing_commands: dict[str, str]
    unsupported_commands: dict[str, str] = Field(default_factory=dict)
    sandbox: dict[str, Any] = Field(default_factory=dict)
    concurrency: dict[str, Any] = Field(default_factory=dict)


class DoctorSnapshot(BaseModel):
    project_id: str
    project_name: str
    git_ok: bool
    git_detail: str
    runtime: RuntimeDiagnostic | None = None
    orig_branch: str | None = None
    head_sha: str | None = None
    adapters: list[CapabilityMatrix] = Field(default_factory=list)
    roles: list[RoleDiagnosticDTO] = Field(default_factory=list)


class DiffSnapshot(BaseModel):
    run_id: str
    base_commit_sha: str
    head_sha: str
    changed_files: list[str] = Field(default_factory=list)
    unified_diff: str = ""


class ArtifactContentResponse(BaseModel):
    run_id: str
    rel_path: str
    content: str
    editable: bool = False
    validation_errors: list[str] = Field(default_factory=list)


class ControlResult(BaseModel):
    ok: bool
    run_id: str
    status: str
    message: str = ""
    validation_errors: list[str] = Field(default_factory=list)
