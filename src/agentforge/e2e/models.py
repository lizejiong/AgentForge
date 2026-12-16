"""Pydantic v2 data models for AgentForge E2E acceptance, snapshots, reports, and waivers."""

from __future__ import annotations

import re
from enum import StrEnum
from pathlib import PurePosixPath, PureWindowsPath
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

REPORT_SCHEMA_VERSION = "1.0"
SLUG_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")


class FeedbackSource(StrEnum):
    MANUAL = "manual"
    INTEGRATION = "integration"
    E2E = "e2e"


class E2eAcceptanceSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    versions: dict[str, str] = Field(default_factory=dict)
    plan_hash: str = Field(min_length=1)
    revision: int = Field(ge=1)

    @field_validator("versions")
    @classmethod
    def _normalize_versions(cls, v: dict[str, str]) -> dict[str, str]:
        normalized: dict[str, str] = {}
        for repo_id in sorted(v.keys()):
            clean_repo = repo_id.strip()
            clean_sha = v[repo_id].strip()
            if not clean_repo:
                raise ValueError("snapshot.versions keys cannot be blank")
            if not clean_sha:
                raise ValueError(f"snapshot.versions[{clean_repo!r}] cannot be blank")
            normalized[clean_repo] = clean_sha
        return normalized


class E2ePlannedCase(BaseModel):
    case_id: str
    ac_ids: list[str] = Field(default_factory=list)
    action: Literal["create", "update", "reuse"]
    target_path: str
    summary: str
    required: bool = True
    kind: Literal["api_flow", "web_ui"] = "web_ui"

    @field_validator("case_id")
    @classmethod
    def _validate_case_id(cls, v: str) -> str:
        v = v.strip()
        if not v or any(c.isspace() for c in v):
            raise ValueError("case_id must be non-empty without whitespace")
        return v

    @field_validator("target_path")
    @classmethod
    def _validate_target_path(cls, v: str) -> str:
        raw = v.replace("\\", "/")
        path = PurePosixPath(raw)
        if (
            path.is_absolute()
            or PureWindowsPath(v).drive
            or ".." in path.parts
            or not path.parts
            or path.parts[0] != "e2e"
            or len(path.parts) < 2
        ):
            raise ValueError("target_path must be a relative path under e2e/")
        return path.as_posix()


class E2eTestPlan(BaseModel):
    enabled: bool = False
    target_repo_id: str | None = None
    cases: list[E2ePlannedCase] = Field(default_factory=list)
    regression_tags: list[str] = Field(default_factory=list)
    notes: str = ""

    @model_validator(mode="after")
    def _validate_enabled_plan(self) -> E2eTestPlan:
        seen: set[str] = set()
        for c in self.cases:
            if c.case_id in seen:
                raise ValueError(f"duplicate case_id in e2e_plan: {c.case_id}")
            seen.add(c.case_id)
        if self.enabled:
            if not (self.target_repo_id and self.target_repo_id.strip()):
                raise ValueError("target_repo_id is required when e2e_plan is enabled")
            if not any(c.required for c in self.cases):
                raise ValueError("至少需要一条 required=True 的必跑用例")
        return self

    @property
    def required_case_ids(self) -> list[str]:
        return [c.case_id for c in self.cases if c.required]


class E2eCounts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total: int = Field(default=0, ge=0)
    passed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    error: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _validate_total(self) -> E2eCounts:
        expected = self.passed + self.failed + self.skipped + self.error
        if self.total != expected:
            raise ValueError(f"counts.total ({self.total}) != sum of statuses ({expected})")
        return self


class FailedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: str = Field(min_length=1)
    url: str = Field(min_length=1)
    status: int | None = None
    trace_id: str = ""
    duration_ms: int = Field(default=0, ge=0)
    headers: dict[str, str] = Field(default_factory=dict)
    response_snippet: str = ""


class E2eCaseAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt: int = Field(ge=1)
    status: Literal["passed", "failed", "skipped", "error"]
    duration_ms: int = Field(default=0, ge=0)
    trace_id: str = ""
    error_summary: str = ""
    video_status: Literal["playable", "expired", "not_recorded", "record_failed"] = "not_recorded"
    video_path: str | None = None
    screenshot_path: str | None = None


class E2eCaseResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1)
    slug: str
    name: str = Field(min_length=1)
    ac_ids: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    kind: Literal["api_flow", "web_ui"] = "web_ui"
    sensitive: bool = False
    status: Literal["passed", "failed", "skipped", "error"]
    duration_ms: int = Field(default=0, ge=0)
    trace_id: str = ""
    error_summary: str = ""
    failed_requests: list[FailedRequest] = Field(default_factory=list)
    console_errors: list[str] = Field(default_factory=list)
    video_status: Literal["playable", "expired", "not_recorded", "record_failed"] = "not_recorded"
    video_path: str | None = None
    screenshot_path: str | None = None
    screenshot_attachment_id: str | None = None
    attempts: list[E2eCaseAttempt] = Field(default_factory=list)

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, v: str) -> str:
        if not SLUG_PATTERN.fullmatch(v) or v in {".", ".."}:
            raise ValueError("invalid case slug")
        return v


class E2eReportSummaryV1(BaseModel):
    """Python counterpart to packages/e2e-core/schemas/report-summary.v1.schema.json."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = REPORT_SCHEMA_VERSION
    e2e_run_id: str = Field(min_length=1)
    requirement_id: str
    repo_id: str | None = None
    scope: Literal["req", "p0", "all"] | None = None
    base_url: str | None = None
    auth_mode: Literal["none", "cookie", "password"] | None = None
    browser_launched: bool | None = None
    snapshot: E2eAcceptanceSnapshot | None = None
    execution_status: Literal["completed", "interrupted"] | None = None
    planned_case_count: int | None = Field(default=None, ge=0)
    started_at: AwareDatetime
    finished_at: AwareDatetime
    duration_ms: int = Field(ge=0)
    counts: E2eCounts
    cases: list[E2eCaseResult]

    @model_validator(mode="after")
    def _validate_unique_cases(self) -> E2eReportSummaryV1:
        seen_ids: set[str] = set()
        seen_slugs: set[str] = set()
        for c in self.cases:
            if c.case_id in seen_ids:
                raise ValueError(f"duplicate case_id in report: {c.case_id}")
            if c.slug in seen_slugs:
                raise ValueError(f"conflicting slug in report: {c.slug}")
            seen_ids.add(c.case_id)
            seen_slugs.add(c.slug)
        return self


class E2eAcceptanceManifestV1(BaseModel):
    """Python counterpart to packages/e2e-core/schemas/acceptance-manifest.v1.schema.json."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = REPORT_SCHEMA_VERSION
    requirement_id: str = Field(min_length=1)
    repo_id: str = Field(min_length=1)
    snapshot: E2eAcceptanceSnapshot
    required_case_ids: list[str] = Field(min_length=1)

    @field_validator("required_case_ids")
    @classmethod
    def _validate_unique_required_ids(cls, v: list[str]) -> list[str]:
        cleaned = [item.strip() for item in v]
        if any(not item for item in cleaned):
            raise ValueError("required_case_ids entries cannot be blank")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("required_case_ids must be unique")
        return cleaned


E2eRunStatus = Literal[
    "queued",
    "running",
    "passed",
    "failed",
    "error",
    "canceled",
    "timed_out",
    "interrupted",
]


class E2eRunSummary(BaseModel):
    """Lightweight run summary persisted per requirement (ordered by monotonic sequence)."""

    schema_version: str = REPORT_SCHEMA_VERSION
    e2e_run_id: str = Field(min_length=1)
    sequence: int = Field(default=0, ge=0)
    requirement_id: str
    repo_id: str = ""
    purpose: Literal["acceptance", "diagnostic"] = "acceptance"
    origin: Literal["local_run", "imported"] = "local_run"
    scope: Literal["req", "p0", "all"] = "req"
    base_url: str = ""
    auth_mode: Literal["none", "cookie", "password"] = "none"
    status: E2eRunStatus
    counts: E2eCounts = Field(default_factory=E2eCounts)
    duration_ms: int = Field(default=0, ge=0)
    snapshot: E2eAcceptanceSnapshot | None = None
    environment_confirmed: bool = False
    execution_complete: bool = True
    planned_case_count: int | None = Field(default=None, ge=0)
    matched_required_case_ids: list[str] = Field(default_factory=list)
    missing_required_case_ids: list[str] = Field(default_factory=list)
    skipped_required_case_ids: list[str] = Field(default_factory=list)
    required_all_passed: bool = False
    parent_run_id: str | None = None
    report_dir: str = ""
    import_digest: str | None = None
    error_message: str = ""
    feedback_id: str | None = None
    started_at: AwareDatetime
    finished_at: AwareDatetime | None = None


class E2eRunDetail(BaseModel):
    """Full run detail loaded on demand from summary.json / meta.json."""

    summary: E2eRunSummary
    cases: list[E2eCaseResult] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_unique_cases(self) -> E2eRunDetail:
        seen_ids: set[str] = set()
        seen_slugs: set[str] = set()
        for c in self.cases:
            if c.case_id in seen_ids:
                raise ValueError(f"duplicate case_id in report: {c.case_id}")
            if c.slug in seen_slugs:
                raise ValueError(f"conflicting slug in report: {c.slug}")
            seen_ids.add(c.case_id)
            seen_slugs.add(c.slug)
        return self


class E2eWaiverRecord(BaseModel):
    reason: str
    waived_at: AwareDatetime
    snapshot: E2eAcceptanceSnapshot
    revoked_at: AwareDatetime | None = None

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("waiver reason cannot be blank")
        return v

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None


E2eAcceptanceStatus = Literal[
    "not_applicable",
    "waiting_repos",
    "pending",
    "running",
    "passed",
    "failed",
    "error",
    "canceled",
    "timed_out",
    "interrupted",
    "waived",
    "stale",
]


class E2eAcceptanceSummary(BaseModel):
    enabled: bool = False
    ready: bool = False
    status: E2eAcceptanceStatus = "not_applicable"
    current_snapshot: E2eAcceptanceSnapshot | None = None
    latest_run: E2eRunSummary | None = None
    latest_acceptance_run: E2eRunSummary | None = None
    waiver: E2eWaiverRecord | None = None
    required_case_ids: list[str] = Field(default_factory=list)
    missing_case_ids: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
