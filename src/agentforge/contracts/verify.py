"""Stage 3 verification contracts: VerificationRules, Findings, TestReport, Triage, AcceptanceReport."""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from agentforge.contracts.base import ArtifactHeader, FileDigest, validate_id_prefix
from agentforge.contracts.external import ExternalDriftEvidence


class RootCause(str, Enum):
    IMPLEMENTATION_DEFECT = "IMPLEMENTATION_DEFECT"
    TEST_DEFECT = "TEST_DEFECT"
    DESIGN_OR_PLAN_DEFECT = "DESIGN_OR_PLAN_DEFECT"
    REQUIREMENT_AMBIGUITY = "REQUIREMENT_AMBIGUITY"
    ENVIRONMENT_FAILURE = "ENVIRONMENT_FAILURE"


class VerificationRulesArtifact(BaseModel):
    header: ArtifactHeader
    entry_mode: Literal["lite", "manual", "verify", "requirement"]
    ac_source: Literal["prd.md", "tasks.yaml", "none"]
    base_commit_sha: str
    submitted_commit_sha: str
    spec_version: int | None = None
    test_cmd: list[str] | None = None
    e2e_cmd: list[str] | None = None
    required_acs: list[str] = Field(default_factory=list)
    optional_acs: list[str] = Field(default_factory=list)
    blocking_severities: list[Literal["Blocker", "Critical", "Major"]] = Field(
        default_factory=lambda: ["Blocker", "Critical", "Major"]
    )


class FindingItem(BaseModel):
    id: str
    severity: Literal["Blocker", "Critical", "Major", "Minor"]
    file: str
    line: int | None = None
    title: str
    description: str
    suggestion: str = ""
    root_cause: RootCause = RootCause.IMPLEMENTATION_DEFECT
    status: Literal["open", "fixed", "verified", "waived"] = "open"
    waiver_reason: str | None = None
    fixed_in_commit: str | None = None
    verified_in_round: int | None = None

    @field_validator("id")
    @classmethod
    def _check_fnd_id(cls, v: str) -> str:
        return validate_id_prefix(v, "FND")


class FindingsPayload(BaseModel):
    """Short structured payload emitted by S3-CR."""

    summary: str = ""
    findings: list[FindingItem] = Field(default_factory=list)


class ReReviewFindingStatus(BaseModel):
    finding_id: str
    closed: bool
    comment: str = ""


class ReReviewPayload(BaseModel):
    """Short structured payload emitted by S3-ReReview."""

    summary: str = ""
    results: list[ReReviewFindingStatus] = Field(default_factory=list)
    new_findings: list[FindingItem] = Field(default_factory=list)


class FindingsArtifact(BaseModel):
    header: ArtifactHeader
    summary: str = ""
    findings: list[FindingItem] = Field(default_factory=list)


class TestCaseEvidence(BaseModel):
    __test__ = False
    id: str
    name: str
    status: Literal["passed", "failed", "skipped", "error"]
    duration_ms: int = 0
    file: str | None = None
    assertion_summary: str = ""


class TestSummary(BaseModel):
    __test__ = False
    total: int = 0
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    pass_rate: float = 0.0
    coverage_summary: str | None = None


class TestReportArtifact(BaseModel):
    """Self-contained minimal test evidence committed with the integration branch."""

    __test__ = False
    header: ArtifactHeader
    verified_commit_sha: str
    command: str
    exit_code: int
    duration_ms: int
    parse_mode: Literal[
        "explicit_junit",
        "explicit_jest_json",
        "explicit_go_json",
        "pytest_junit",
        "go_json",
        "vitest_junit",
        "jest_json",
        "raw_output",
        "not_configured",
    ]
    summary: TestSummary = Field(default_factory=TestSummary)
    cases: list[TestCaseEvidence] = Field(default_factory=list)
    redacted_excerpt: str = ""  # Capped at 4 KB
    e2e_status: Literal["Passed", "Failed", "NotApplicable"] = "NotApplicable"
    e2e_summary: str = ""


class TriageResult(BaseModel):
    external_drift: list[ExternalDriftEvidence] = Field(default_factory=list)
    """Short structured payload emitted by S3-Triage."""

    root_cause: RootCause
    summary: str
    affected_files: list[str] = Field(default_factory=list)
    failing_tests: list[str] = Field(default_factory=list)
    recommended_action: str = ""


class ACVerdict(BaseModel):
    ac_id: str
    required: bool = True
    status: Literal["Verified", "Failed", "Unverifiable"]
    evidence_case_ids: list[str] = Field(default_factory=list)
    rationale: str = ""
    config_guidance: str | None = None


class AuditDraft(BaseModel):
    """Short structured payload emitted by S3-Audit before deterministic gate verification."""

    summary: str = ""
    verdicts: list[ACVerdict] = Field(default_factory=list)
    test_authenticity_notes: list[str] = Field(default_factory=list)


class FixTrailEntry(BaseModel):
    round: int
    commit_sha: str
    kind: Literal["fix-squash", "testgen-squash", "rework-squash", "manual-rescue"]
    finding_ids: list[str] = Field(default_factory=list)
    rereview_passed: bool | None = None


class AcceptanceReportArtifact(BaseModel):
    header: ArtifactHeader
    entry_mode: Literal["lite", "manual", "verify", "requirement"]
    submitted_commit_sha: str
    verified_commit_sha: str
    fix_trail: list[FixTrailEntry] = Field(default_factory=list)
    verdicts: list[ACVerdict] = Field(default_factory=list)
    check_scope_line: str
    result_line: str
    passed: bool
    blocking_reasons: list[str] = Field(default_factory=list)
    config_guidance: str | None = None
    files: list[FileDigest] = Field(default_factory=list)
