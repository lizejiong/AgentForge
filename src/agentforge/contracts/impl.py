"""Stage 2 implementation contracts: RepoBaseline, TaskDAG, ChangeBundle."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from agentforge.contracts.base import ArtifactHeader, FileDigest, validate_id_prefix
from agentforge.contracts.external import ExternalChange


class CommandCheckResult(BaseModel):
    name: str
    command: str
    exit_code: int
    passed: bool
    duration_ms: int
    excerpt: str = ""


class RepoBaselineArtifact(BaseModel):
    header: ArtifactHeader
    base_commit_sha: str
    orig_branch: str
    healthy: bool
    checks: list[CommandCheckResult] = Field(default_factory=list)
    failure_summary: str | None = None


class AcceptanceCriterion(BaseModel):
    id: str
    description: str
    required: bool = True

    @field_validator("id")
    @classmethod
    def _check_ac_id(cls, v: str) -> str:
        return validate_id_prefix(v, "AC")


class TaskItem(BaseModel):
    id: str
    title: str
    objective: str
    ac_refs: list[str] = Field(default_factory=list)
    td_refs: list[str] = Field(default_factory=list)
    expected_files: list[str] = Field(default_factory=list)
    external_change_targets: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    self_check_cmd: str | None = None
    wave: int | None = None

    @field_validator("id")
    @classmethod
    def _check_task_id(cls, v: str) -> str:
        return validate_id_prefix(v, "TASK")


class TaskDAGPayload(BaseModel):
    """Short structured payload emitted by S2-Plan."""

    summary: str = ""
    acceptance_criteria: list[AcceptanceCriterion] = Field(default_factory=list)
    tasks: list[TaskItem] = Field(default_factory=list)


class TaskDAGArtifact(BaseModel):
    header: ArtifactHeader
    summary: str = ""
    ac_frozen: bool = False
    acceptance_criteria: list[AcceptanceCriterion] = Field(default_factory=list)
    tasks: list[TaskItem] = Field(default_factory=list)


class TaskExecutionSummary(BaseModel):
    task_id: str
    wave: int
    agent: str
    status: Literal["completed", "failed", "canceled", "pending_reverify"]
    commit_sha: str | None = None
    changed_files: list[str] = Field(default_factory=list)
    self_check_passed: bool = False
    duration_ms: int = 0


class ChangeBundleArtifact(BaseModel):
    header: ArtifactHeader
    base_commit_sha: str
    submitted_commit_sha: str
    integration_branch: str
    tasks: list[TaskExecutionSummary] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    files: list[FileDigest] = Field(default_factory=list)
    external_changes: list[ExternalChange] = Field(default_factory=list)
    external_manifest_digest: str = ""
    external_payload_digests: dict[str, str] = Field(default_factory=dict)
