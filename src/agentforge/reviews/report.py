"""Run evidence and validated review payloads."""

from __future__ import annotations

import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from agentforge.control.models import RunSnapshot
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.store import EventLog
from agentforge.reviews.versions import ConfigurationSnapshot, Value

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


class Evidence(BaseModel):
    id: str
    step: str | None = None
    detail: str
    invocation_id: str | None = None
    event_seq: int | None = None


class Metric(BaseModel):
    label: str
    value: str


class SuggestionDraft(BaseModel):
    kind: Literal["configuration", "code"]
    title: str = Field(min_length=1, max_length=160)
    rationale: str = Field(min_length=1, max_length=2000)
    verification: str = Field(min_length=1, max_length=1600)
    evidence_ids: list[str] = Field(min_length=1, max_length=12)
    target: str | None = None
    after: Value = None
    proposed_fix: str | None = Field(default=None, max_length=4000)


class Diagnosis(BaseModel):
    conclusion: str = Field(min_length=1, max_length=500)
    evidence_ids: list[str] = Field(default_factory=list, max_length=12)
    key_metrics: list[str] = Field(default_factory=list, max_length=5)
    suggestions: list[SuggestionDraft] = Field(default_factory=list, max_length=8)


class Suggestion(SuggestionDraft):
    id: str
    before: Value = None
    base_revision: int = 0


class Review(BaseModel):
    id: str
    run_id: str
    project_id: str
    run_revision: str
    created_at: str
    state: Literal["running", "completed", "failed"] = "running"
    source_revision: str | None = None
    metrics: list[Metric]
    evidence: list[Evidence]
    conclusion: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    suggestions: list[Suggestion] = Field(default_factory=list)
    error: str | None = None


def collect_review(snapshot: RunSnapshot, events: EventLog) -> tuple[list[Metric], list[Evidence]]:
    calls = snapshot.invocations
    retries = 0
    retry_duration = 0
    evidence = [
        Evidence(
            id="run",
            step=snapshot.current_step,
            detail=redact_text(
                f"{snapshot.status} {snapshot.pause_context.get('message') or snapshot.pause_context.get('error') or snapshot.pause_reason or ''}"
            )[:650],
        )
    ]
    for call in calls:
        retry = (call.get("attempt") or 1) > 1 or call.get("trigger_reason") in RETRY
        retries += int(retry)
        if retry:
            retry_duration += call["duration_ms"]
        inv_id = call["invocation_id"]
        detail = redact_text(
            f"{call['role_name']} {call.get('prompt_id') or ''} · "
            f"{call.get('trigger_reason')} · {call['exit_reason']} · "
            f"{call['duration_ms']}ms · 输入 Token {call.get('input_tokens')} · "
            f"输出 Token {call.get('output_tokens')} · {call.get('error_summary') or ''}"
        )[:600]
        evidence.append(
            Evidence(
                id=f"call:{inv_id}", invocation_id=inv_id, step=call["step_key"], detail=detail
            )
        )

    history = events.read_since()
    for event in history:
        if event.event_type.startswith(
            (
                "invocation.progress",
                "invocation.session",
                "invocation.finished",
                "invocation.started",
            )
        ):
            continue
        evidence.append(
            Evidence(
                id=f"event:{event.seq}",
                step=event.step_key,
                event_seq=event.seq,
                detail=redact_text(f"{event.event_type} {event.payload}")[:650],
            )
        )
    expected = [rel for stage in snapshot.planned_stages for rel in ARTIFACTS.get(stage, ())]
    missing = [rel for rel in expected if rel not in snapshot.artifacts_list]
    evidence.append(
        Evidence(
            id="artifacts",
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
        f"{token_total:,}（{token_calls}/{len(calls)} 次调用上报）" if token_calls else "未上报"
    )
    wall = max(
        0,
        (
            datetime.fromisoformat(snapshot.updated_at)
            - datetime.fromisoformat(snapshot.created_at)
        ).total_seconds(),
    )
    metrics = [
        Metric(label="重试或返工", value=f"{retries} 次"),
        Metric(label="累计调用耗时", value=f"{snapshot.cost.total_duration_ms / 1000:.1f} 秒"),
        Metric(label="Token", value=token_text),
        Metric(label="关键产物", value=f"{len(expected) - len(missing)}/{len(expected)} 项"),
    ]
    if retries:
        metrics.append(Metric(label="重试与返工调用耗时", value=f"{retry_duration / 1000:.1f} 秒"))
    if history:
        metrics.append(Metric(label="运行跨度（含等待）", value=f"{wall:.1f} 秒"))
    # Keep the opening/closing facts and prefer failure/retry records if the trace is large.
    if len(evidence) > 180:
        important = {
            c["invocation_id"]
            for c in calls
            if c.get("exit_reason") != "succeeded" or c.get("trigger_reason") in RETRY
        }
        priority = [item for item in evidence if item.invocation_id in important][-85:]
        selected = {item.id for item in priority}
        evidence = [
            evidence[0],
            *priority,
            *[x for x in evidence[1:-1] if x.id not in selected][-90:],
            evidence[-1],
        ]
    return metrics, evidence


def read_configuration(path: Path) -> ConfigurationSnapshot | None:
    if path.is_file():
        return ConfigurationSnapshot.model_validate_json(path.read_bytes())
    return None
