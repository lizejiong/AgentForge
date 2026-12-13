"""Run and requirement evidence collection plus validated review payloads."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from agentforge.kernel.redactor import redact_text
from agentforge.kernel.store import EventLog
from agentforge.reviews.versions import ConfigurationSnapshot, Value

if TYPE_CHECKING:
    from agentforge.control.controller import WorkflowController
    from agentforge.control.models import RunSnapshot

STOPPED = {"COMPLETED", "FAILED", "CANCELED", "ESCALATED"}
RETRY = {
    "schema_retry",
    "plan_retry",
    "self_heal",
    "rework",
    "triage_fix",
    "cr_fix",
    "rereview",
    "conflict",
}
ARTIFACTS = {
    "stage2": ("spec/spec-bundle.yaml", "impl/tasks.yaml", "impl/change-bundle.yaml"),
    "stage3": ("verify/findings.yaml", "verify/test-report.yaml", "verify/acceptance-report.yaml"),
}
COLLECTED_ARTIFACTS = (
    "impl/tasks.yaml",
    "verify/findings.yaml",
    "verify/test-report.yaml",
    "verify/acceptance-report.yaml",
)
MAX_REPO_TRACE_ITEMS = 1500
MAX_ARTIFACT_CHARS = 24000
SOURCE = Path(__file__).resolve().parents[1]
SOURCE_REPO = "lizejiong/AgentForge"


def source_revision() -> str | None:
    if configured := os.environ.get("AGENTFORGE_SOURCE_REVISION"):
        return configured.strip() or None
    checkout = SOURCE.parent.parent
    if not (checkout / ".git").exists():
        return None
    try:
        return subprocess.check_output(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True, timeout=5
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


class Subject(BaseModel):
    kind: Literal["requirement", "run"]
    id: str


class Evidence(BaseModel):
    id: str
    repo_id: str | None = None
    step: str | None = None
    detail: str
    invocation_id: str | None = None
    event_seq: int | None = None


class Metric(BaseModel):
    label: str
    value: str


class RoleBreakdown(BaseModel):
    role: str
    label: str
    calls: int = 0
    duration_ms: int = 0
    tokens: int = 0


class BottleneckItem(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    repo_id: str | None = None
    impact: str = Field(default="", max_length=240)
    cause: str = Field(default="", max_length=600)


ROLE_LABELS: dict[str, str] = {
    "analyst": "需求分析",
    "planner": "任务规划",
    "coder": "代码实现",
    "reviewer": "代码审查",
    "rereviewer": "问题复审",
    "fixer": "审查修复",
    "testgen": "测试补齐",
    "triage": "失败排查",
    "auditor": "准出审计",
}


def format_duration_cn(seconds: float) -> str:
    if seconds <= 0:
        return "0 秒"
    if seconds < 60:
        return f"{seconds:.1f} 秒"
    total_sec = int(round(seconds))
    mins, secs = divmod(total_sec, 60)
    if mins < 60:
        return f"{mins} 分 {secs} 秒" if secs else f"{mins} 分钟"
    hours, rem_mins = divmod(mins, 60)
    return f"{hours} 小时 {rem_mins} 分" if rem_mins else f"{hours} 小时"


def format_tokens_short(count: int) -> str:
    if count <= 0:
        return "0"
    if count >= 1_000_000:
        return f"{count / 1_000_000:.2f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}K"
    return str(count)


class ReviewRun(BaseModel):
    repo_id: str
    run_id: str | None = None
    project_id: str | None = None
    run_revision: str | None = None
    status: str
    source_revision: str | None = None
    metrics: list[Metric] = Field(default_factory=list)


class SuggestionDraft(BaseModel):
    kind: Literal["configuration", "code"]
    scope: Literal["requirement", "shared", "repository", "source"] = "repository"
    repo_ids: list[str] = Field(default_factory=list, max_length=20)
    basis_repo_id: str | None = None
    title: str = Field(min_length=1, max_length=160)
    rationale: str = Field(min_length=1, max_length=2000)
    expected_impact: str = Field(default="", max_length=300)
    verification: str = Field(min_length=1, max_length=1600)
    evidence_ids: list[str] = Field(min_length=1, max_length=12)
    target: str | None = None
    after: Value = None
    proposed_fix: str | None = Field(default=None, max_length=4000)


class Diagnosis(BaseModel):
    health: Literal["smooth", "optimizable", "needs_attention"] = "smooth"
    conclusion: str = Field(min_length=1, max_length=500)
    highlights: list[str] = Field(default_factory=list, max_length=4)
    bottlenecks: list[BottleneckItem] = Field(default_factory=list, max_length=5)
    evidence_ids: list[str] = Field(default_factory=list, max_length=12)
    key_metrics: list[str] = Field(default_factory=list, max_length=6)
    repo_findings: dict[str, str] = Field(default_factory=dict)
    cross_repo_findings: list[str] = Field(default_factory=list, max_length=5)
    suggestions: list[SuggestionDraft] = Field(default_factory=list, max_length=10)


class Suggestion(SuggestionDraft):
    id: str
    before: Value = None
    base_revision: int = 0


class Review(BaseModel):
    id: str
    subject: Subject
    runs: list[ReviewRun] = Field(default_factory=list)
    created_at: str
    state: Literal["running", "completed", "failed"] = "running"
    source_revisions: list[str] = Field(default_factory=list)
    metrics: list[Metric] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    health: Literal["smooth", "optimizable", "needs_attention"] | None = None
    conclusion: str | None = None
    highlights: list[str] = Field(default_factory=list)
    bottlenecks: list[BottleneckItem] = Field(default_factory=list)
    role_breakdown: list[RoleBreakdown] = Field(default_factory=list)
    timing_summary: dict[str, float | int] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)
    repo_findings: dict[str, str] = Field(default_factory=dict)
    cross_repo_findings: list[str] = Field(default_factory=list)
    suggestions: list[Suggestion] = Field(default_factory=list)
    error: str | None = None
    previous_requirement_id: str | None = None


@dataclass
class RunStats:
    retries: int = 0
    rollbacks: int = 0
    escalations: int = 0
    retry_duration_ms: int = 0
    total_duration_ms: int = 0
    total_tokens: int = 0
    token_calls: int = 0
    total_calls: int = 0
    artifacts_ok: int = 0
    artifacts_total: int = 0
    wall_sec: float = 0.0
    created_at: str | None = None
    updated_at: str | None = None
    by_role: dict[str, dict[str, int]] | None = None


@dataclass
class RunBundle:
    run: ReviewRun
    evidence: list[Evidence]
    configuration: ConfigurationSnapshot | None
    stats: RunStats
    truncated: int = 0


def _is_pause_or_failure_event(event_type: str) -> bool:
    lowered = event_type.lower()
    return any(
        token in lowered
        for token in ("error", "fail", "pause", "escalat", "cancel", "rollback", "reject", "timeout")
    )


def _trim_repo_evidence(
    evidence: list[Evidence],
    calls: list[dict],
    events_by_seq: dict[int, str],
    limit: int = MAX_REPO_TRACE_ITEMS,
) -> tuple[list[Evidence], int]:
    """Keep opening/closing/artifacts and trim middle trace items by priority if over limit."""
    if len(evidence) <= limit:
        return evidence, 0

    pinned: list[Evidence] = []
    candidates: list[Evidence] = []
    for item in evidence:
        suffix = item.id.split(":", 1)[1] if ":" in item.id else item.id
        if suffix in ("run", "artifacts") or suffix.startswith("artifact:"):
            pinned.append(item)
        else:
            candidates.append(item)

    budget = max(0, limit - len(pinned))
    if len(candidates) <= budget:
        return evidence, 0

    calls_by_id = {c["invocation_id"]: c for c in calls}
    tier1: list[Evidence] = []  # failed or retry calls
    tier2: list[Evidence] = []  # pause / failure events
    tier3_calls: list[tuple[tuple[float, int], Evidence]] = []  # other calls sorted by cost/duration
    tier4: list[Evidence] = []  # other events

    for item in candidates:
        if item.invocation_id and item.invocation_id in calls_by_id:
            call = calls_by_id[item.invocation_id]
            is_retry = (call.get("attempt") or 1) > 1 or call.get("trigger_reason") in RETRY
            is_failed = call.get("exit_reason") != "succeeded"
            if is_failed or is_retry:
                tier1.append(item)
            else:
                score = (float(call.get("cost_usd") or 0.0), int(call.get("duration_ms") or 0))
                tier3_calls.append((score, item))
        elif item.event_seq is not None and _is_pause_or_failure_event(
            events_by_seq.get(item.event_seq, "")
        ):
            tier2.append(item)
        else:
            tier4.append(item)

    tier3_calls.sort(key=lambda pair: pair[0], reverse=True)
    ordered = [*tier1, *tier2, *(item for _, item in tier3_calls), *tier4]
    kept_ids = {item.id for item in pinned} | {item.id for item in ordered[:budget]}
    kept = [item for item in evidence if item.id in kept_ids]
    return kept, len(evidence) - len(kept)


def collect_review(
    snapshot: RunSnapshot,
    events: EventLog,
    *,
    repo_id: str | None = None,
) -> tuple[list[Metric], list[Evidence], RunStats, dict[int, str]]:
    prefix = f"{repo_id}:" if repo_id else ""
    calls = snapshot.invocations
    retries = 0
    retry_duration = 0
    by_role: dict[str, dict[str, int]] = {}
    evidence = [
        Evidence(
            id=f"{prefix}run",
            repo_id=repo_id,
            step=snapshot.current_step,
            detail=redact_text(
                f"{snapshot.status} {snapshot.pause_context.get('message') or snapshot.pause_context.get('error') or snapshot.pause_reason or ''}"
            )[:650],
        )
    ]
    for call in calls:
        cycle_num = int(call.get("cycle") or 1)
        retry = (call.get("attempt") or 1) > 1 or call.get("trigger_reason") in RETRY
        is_rework_call = retry or cycle_num > 1
        retries += int(retry)
        if is_rework_call:
            retry_duration += int(call.get("duration_ms") or 0)
        role_key = str(call.get("role_name") or "other")
        role_bucket = by_role.setdefault(role_key, {"calls": 0, "duration_ms": 0, "tokens": 0})
        role_bucket["calls"] += 1
        role_bucket["duration_ms"] += int(call.get("duration_ms") or 0)
        role_bucket["tokens"] += int(call.get("input_tokens") or 0) + int(call.get("output_tokens") or 0)
        inv_id = call["invocation_id"]
        detail = redact_text(
            f"{ROLE_LABELS.get(role_key, role_key)}（第 {cycle_num} 轮）· "
            f"{call.get('trigger_reason')} · {call['exit_reason']} · "
            f"{format_duration_cn(int(call.get('duration_ms') or 0) / 1000)} · "
            f"模型用量 {format_tokens_short(int(call.get('input_tokens') or 0) + int(call.get('output_tokens') or 0))}"
            f"{' · ' + str(call.get('error_summary')) if call.get('error_summary') else ''}"
        )[:600]
        evidence.append(
            Evidence(
                id=f"{prefix}call:{inv_id}",
                repo_id=repo_id,
                invocation_id=inv_id,
                step=call["step_key"],
                detail=detail,
            )
        )

    history = events.read_since()
    events_by_seq: dict[int, str] = {}
    escalations = 0
    for event in history:
        if event.event_type == "run.escalated":
            escalations += 1
        if event.event_type.startswith(
            (
                "invocation.progress",
                "invocation.session",
                "invocation.finished",
                "invocation.started",
            )
        ):
            continue
        events_by_seq[event.seq] = event.event_type
        evidence.append(
            Evidence(
                id=f"{prefix}event:{event.seq}",
                repo_id=repo_id,
                step=event.step_key,
                event_seq=event.seq,
                detail=redact_text(f"{event.event_type} {event.payload}")[:650],
            )
        )
    rollbacks = max(int(snapshot.cross_stage_rollbacks or 0), max(0, int(snapshot.current_cycle or 1) - 1))
    rework_total = retries + rollbacks
    expected = [rel for stage in snapshot.planned_stages for rel in ARTIFACTS.get(stage, ())]
    missing = [rel for rel in expected if rel not in snapshot.artifacts_list]
    evidence.append(
        Evidence(
            id=f"{prefix}artifacts",
            repo_id=repo_id,
            detail=(
                f"已有 {len(expected) - len(missing)}/{len(expected)} 项关键产物。"
                + (f"缺失：{', '.join(missing)}。" if missing else "")
                + ("验收报告已失效。" if snapshot.report_valid is False else "")
            ),
        )
    )
    token_calls = sum(
        any(call.get(k) is not None for k in ("input_tokens", "output_tokens")) for call in calls
    )
    token_total = snapshot.cost.total_input_tokens + snapshot.cost.total_output_tokens
    token_text = (
        f"{format_tokens_short(token_total)}（{len(calls)} 次调用）" if token_calls else "未上报"
    )
    wall = max(
        0.0,
        (
            datetime.fromisoformat(snapshot.updated_at)
            - datetime.fromisoformat(snapshot.created_at)
        ).total_seconds(),
    )
    rework_label = f"{rework_total} 次"
    if rollbacks > 0 or escalations > 0:
        parts = []
        if rollbacks > 0:
            parts.append(f"打回 {rollbacks} 轮")
        if escalations > 0:
            parts.append(f"拦截 {escalations} 次")
        if retries > 0:
            parts.append(f"重试 {retries} 次")
        rework_label = f"{rework_total} 次（{'，'.join(parts)}）"
    metrics = [
        Metric(label="重试或返工", value=rework_label),
        Metric(label="累计调用耗时", value=format_duration_cn(snapshot.cost.total_duration_ms / 1000)),
        Metric(label="Token", value=token_text),
        Metric(label="关键产物", value=f"{len(expected) - len(missing)}/{len(expected)} 项"),
    ]
    if retries:
        metrics.append(Metric(label="重试与返工调用耗时", value=f"{retry_duration / 1000:.1f} 秒"))
    if history:
        metrics.append(Metric(label="运行跨度（含等待）", value=f"{wall:.1f} 秒"))
    stats = RunStats(
        retries=retries,
        rollbacks=rollbacks,
        escalations=escalations,
        retry_duration_ms=retry_duration,
        total_duration_ms=snapshot.cost.total_duration_ms,
        total_tokens=token_total,
        token_calls=token_calls,
        total_calls=len(calls),
        artifacts_ok=len(expected) - len(missing),
        artifacts_total=len(expected),
        wall_sec=wall,
        created_at=snapshot.created_at,
        updated_at=snapshot.updated_at,
        by_role=by_role,
    )
    return metrics, evidence, stats, events_by_seq


def collect_run_evidence(
    ctrl: WorkflowController,
    run_id: str,
    repo_id: str = "default",
    *,
    max_trace_items: int = MAX_REPO_TRACE_ITEMS,
) -> RunBundle:
    """Collect deterministic metrics, evidence, artifacts, and frozen config for one Run."""
    snapshot = ctrl.get_status(run_id)
    run = ctrl.store.get_run(run_id)
    if run is None:
        raise KeyError("未找到运行。")
    engine = ctrl._engine_for_run(run)
    metrics, evidence, stats, events_by_seq = collect_review(
        snapshot,
        EventLog(engine.event_log_path(run.run_slug), run_id),
        repo_id=repo_id,
    )
    for artifact in COLLECTED_ARTIFACTS:
        if artifact not in snapshot.artifacts_list:
            continue
        try:
            detail = ctrl.get_artifact(run_id, artifact).content
        except (OSError, ValueError):
            continue
        evidence.append(
            Evidence(
                id=f"{repo_id}:artifact:{artifact}",
                repo_id=repo_id,
                detail=redact_text(detail)[:MAX_ARTIFACT_CHARS],
            )
        )
    evidence, truncated = _trim_repo_evidence(
        evidence, snapshot.invocations, events_by_seq, limit=max_trace_items
    )
    configuration = read_configuration(engine.review_snapshot_path(run.run_slug))
    revision_file = engine.run_state_dir(run.run_slug) / "source_revision.txt"
    revision = revision_file.read_text(encoding="utf-8").strip() if revision_file.is_file() else None
    review_run = ReviewRun(
        repo_id=repo_id,
        run_id=run_id,
        project_id=snapshot.project_id,
        run_revision=snapshot.updated_at,
        status=snapshot.status,
        source_revision=revision or None,
        metrics=metrics,
    )
    return RunBundle(
        run=review_run,
        evidence=evidence,
        configuration=configuration,
        stats=stats,
        truncated=truncated,
    )


def read_configuration(path: Path) -> ConfigurationSnapshot | None:
    if path.is_file():
        return ConfigurationSnapshot.model_validate_json(path.read_bytes())
    return None
