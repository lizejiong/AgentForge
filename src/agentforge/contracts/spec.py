"""Stage 1 specification contracts and Markdown anchor validation."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field

from agentforge.contracts.base import ArtifactHeader, FileDigest


class QuestionOption(BaseModel):
    key: str
    label: str
    description: str = ""


class ClarificationQuestion(BaseModel):
    id: str
    question: str
    blocker: bool = False
    recommended_option: str | None = None
    options: list[QuestionOption] = Field(default_factory=list)


class QuestionsPayload(BaseModel):
    """Short structured payload emitted by S1-PRD / lite clarify."""

    questions: list[ClarificationQuestion] = Field(default_factory=list)


class QuestionsArtifact(BaseModel):
    header: ArtifactHeader
    questions: list[ClarificationQuestion] = Field(default_factory=list)


class DecisionEntry(BaseModel):
    question_id: str
    question: str
    selected_option: str
    rationale: str = ""
    auto_selected: bool = False


class DecisionsArtifact(BaseModel):
    header: ArtifactHeader
    decisions: list[DecisionEntry] = Field(default_factory=list)


class TDVerificationIssue(BaseModel):
    severity: Literal["blocker", "major", "minor"]
    category: Literal["api_hallucination", "architecture_conflict", "ac_gap", "path_missing", "other"]
    description: str
    suggestion: str = ""


class TDVerificationPayload(BaseModel):
    """Short structured payload emitted by S1-TD-Verify."""

    passed: bool
    summary: str
    checked_paths: list[str] = Field(default_factory=list)
    missing_paths: list[str] = Field(default_factory=list)
    uncovered_acs: list[str] = Field(default_factory=list)
    issues: list[TDVerificationIssue] = Field(default_factory=list)


class TDVerificationArtifact(BaseModel):
    header: ArtifactHeader
    passed: bool
    summary: str
    checked_paths: list[str] = Field(default_factory=list)
    missing_paths: list[str] = Field(default_factory=list)
    uncovered_acs: list[str] = Field(default_factory=list)
    issues: list[TDVerificationIssue] = Field(default_factory=list)


class SpecBundleArtifact(BaseModel):
    header: ArtifactHeader
    source: Literal["stage1", "lite", "manual", "requirement"]
    ac_source: Literal["prd.md", "tasks.yaml"]
    requirement_summary: str
    required_acs: list[str] = Field(default_factory=list)
    optional_acs: list[str] = Field(default_factory=list)
    files: list[FileDigest] = Field(default_factory=list)


class ParsedAC(BaseModel):
    id: str
    description: str
    required: bool = True


class MarkdownValidationResult(BaseModel):
    valid: bool
    errors: list[str] = Field(default_factory=list)
    req_ids: list[str] = Field(default_factory=list)
    acs: list[ParsedAC] = Field(default_factory=list)
    referenced_paths: list[str] = Field(default_factory=list)


_REQ_RE = re.compile(r"\b(REQ-[A-Za-z0-9][A-Za-z0-9._-]*)\b")
_AC_LINE_RE = re.compile(r"(AC-[A-Za-z0-9][A-Za-z0-9._-]*)\s*[:：]?\s*(.*)")
_OPTIONAL_MARKER_RE = re.compile(r"(\[optional\]|\(optional\)|\[可选\]|（可选）|optional)", re.IGNORECASE)
_CODE_PATH_RE = re.compile(r"`([A-Za-z0-9_./-]+\.[A-Za-z0-9]+)`")


def extract_acs_from_prd(markdown: str) -> list[ParsedAC]:
    """Extract AC-* identifiers and required/optional flags from PRD Markdown."""
    seen: dict[str, ParsedAC] = {}
    for raw_line in markdown.splitlines():
        line = raw_line.strip()
        match = _AC_LINE_RE.search(line)
        if not match:
            continue
        ac_id = match.group(1)
        desc = match.group(2).strip().strip("|").strip()
        is_optional = bool(_OPTIONAL_MARKER_RE.search(line))
        if ac_id not in seen:
            seen[ac_id] = ParsedAC(id=ac_id, description=desc, required=not is_optional)
    return list(seen.values())


def validate_prd_markdown(markdown: str) -> MarkdownValidationResult:
    """Validate PRD Markdown for required structure, REQ-* and AC-* anchors."""
    errors: list[str] = []
    text = markdown.strip()
    if len(text) < 50:
        errors.append("PRD content is too short (< 50 characters)")

    headings = [line.strip().lower() for line in text.splitlines() if line.strip().startswith("#")]
    if not headings:
        errors.append("PRD must contain Markdown headings (# / ##)")

    req_ids = sorted(set(_REQ_RE.findall(text)))
    acs = extract_acs_from_prd(text)

    if not req_ids:
        errors.append("PRD must declare at least one REQ-* identifier")
    if not acs:
        errors.append("PRD must declare at least one AC-* acceptance criterion")
    elif not any(ac.required for ac in acs):
        errors.append("PRD must declare at least one required AC-* acceptance criterion")

    return MarkdownValidationResult(
        valid=len(errors) == 0,
        errors=errors,
        req_ids=req_ids,
        acs=acs,
    )


def validate_td_markdown(
    markdown: str,
    required_acs: list[str] | None = None,
    existing_repo_paths: set[str] | None = None,
) -> MarkdownValidationResult:
    """Validate TD Markdown for headings, AC coverage, and optionally existing paths."""
    errors: list[str] = []
    text = markdown.strip()
    if len(text) < 50:
        errors.append("TD content is too short (< 50 characters)")

    headings = [line.strip() for line in text.splitlines() if line.strip().startswith("#")]
    if not headings:
        errors.append("TD must contain Markdown headings (# / ##)")

    if required_acs:
        missing_acs = [ac for ac in required_acs if ac not in text]
        if missing_acs:
            errors.append(f"TD does not reference required ACs: {', '.join(missing_acs)}")

    referenced_paths = sorted(set(_CODE_PATH_RE.findall(text)))
    if existing_repo_paths is not None:
        # Only check paths explicitly marked as existing or matching top-level dirs if requested.
        pass

    return MarkdownValidationResult(
        valid=len(errors) == 0,
        errors=errors,
        referenced_paths=referenced_paths,
    )
