"""Requirement-level evidence collection and deterministic metric aggregation."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

import yaml

from agentforge.control.resolver import make_project_id
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.store import EventLog, SqliteStateStore
from agentforge.reviews import report as report_mod
from agentforge.reviews.report import (
    MAX_ARTIFACT_CHARS,
    ROLE_LABELS,
    Evidence,
    Metric,
    ReviewRun,
    RoleBreakdown,
    RunStats,
    collect_run_evidence,
    format_duration_cn,
    format_tokens_short,
    read_configuration,
)
from agentforge.reviews.versions import ConfigurationSnapshot

if TYPE_CHECKING:
    from agentforge.requirements.controller import RequirementController


@dataclass
class RequirementBundle:
    runs: list[ReviewRun]
    metrics: list[Metric]
    evidence: list[Evidence]
    configurations: dict[str, ConfigurationSnapshot] = field(default_factory=dict)
    analysis_configuration: ConfigurationSnapshot | None = None
    prd_markdown: str = ""
    plan_yaml: str = ""
    source_revisions: list[str] = field(default_factory=list)
    previous_requirement_id: str | None = None
    truncated: dict[str, int] = field(default_factory=dict)
    integration_summary: list[str] = field(default_factory=list)
    role_breakdown: list[RoleBreakdown] = field(default_factory=list)
    timing_summary: dict[str, float | int] = field(default_factory=dict)


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _compute_wait_seconds(req_events) -> tuple[float, float]:
    """Estimate dependency wait and HITL approval wait from requirement/run events."""
    dep_wait = 0.0
    hitl_wait = 0.0
    dep_start: datetime | None = None
    hitl_start: datetime | None = None
    for event in req_events:
        ts = _parse_iso(event.ts)
        if ts is None:
            continue
        etype = event.event_type.lower()
        if "wait" in etype and "dep" in etype:
            if dep_start is None:
                dep_start = ts
        elif dep_start is not None and ("dispatch" in etype or "started" in etype):
            dep_wait += max(0.0, (ts - dep_start).total_seconds())
            dep_start = None
        if "pause" in etype or "approval" in etype or "clarif" in etype:
            if hitl_start is None:
                hitl_start = ts
        elif hitl_start is not None and ("approv" in etype or "resum" in etype):
            hitl_wait += max(0.0, (ts - hitl_start).total_seconds())
            hitl_start = None
    return dep_wait, hitl_wait


def collect_requirement_evidence(
    req_ctrl: RequirementController,
    requirement_id: str,
    *,
    max_repo_trace_items: int | None = None,
) -> RequirementBundle:
    limit = report_mod.MAX_REPO_TRACE_ITEMS if max_repo_trace_items is None else max_repo_trace_items
    """Deterministically collect requirement-level, cross-repo, and per-repo evidence."""
    status = req_ctrl.status(requirement_id)
    record = status.requirement
    plan = record.plan
    frozen_repos = req_ctrl._frozen_repositories(record)

    evidence: list[Evidence] = []
    prd_markdown = redact_text(status.prd_markdown or "")[:MAX_ARTIFACT_CHARS]
    plan_yaml = (
        redact_text(
            yaml.safe_dump(plan.model_dump(mode="json"), allow_unicode=True, sort_keys=False)
        )[:MAX_ARTIFACT_CHARS]
        if plan is not None
        else ""
    )

    # Requirement-level core evidence
    if prd_markdown:
        evidence.append(
            Evidence(
                id="req:prd",
                detail=f"统一 PRD（{len(prd_markdown)} 字符），全文见 evidence/requirement/prd.md",
            )
        )
    if plan_yaml:
        evidence.append(
            Evidence(
                id="req:plan",
                detail=f"交付计划（{len(plan.repositories)} 个仓库，{len(plan.requirements)} 项需求，{len(plan.acceptance)} 项验收），全文见 evidence/requirement/plan.yaml",
            )
        )
    if plan and plan.clarifications:
        clarification_lines = [
            f"{c.id or '#'} {c.question} -> 决策: {c.decision or c.recommended or '未定'}"
            for c in plan.clarifications
        ]
        evidence.append(
            Evidence(
                id="req:clarifications",
                detail=redact_text(" | ".join(clarification_lines))[:1200],
            )
        )

    evidence.append(
        Evidence(
            id="req:lineage",
            detail=redact_text(
                f"version=v{record.version}"
                + (
                    f" · previous_requirement_id={record.previous_requirement_id}"
                    if record.previous_requirement_id
                    else ""
                )
                + (f" · dispatch_error={record.dispatch_error}" if record.dispatch_error else "")
            )[:650],
        )
    )

    if plan and plan.external_references:
        stale = sum(ref.stale for ref in plan.external_references)
        evidence.append(Evidence(id="external:references", detail=f"{len(plan.external_references)} external references, {stale} stale"))
    for item in record.external_drift:
        evidence.append(Evidence(id=f"external:drift:{item.resource_id}", detail=redact_text(item.model_dump_json())[:1200]))
    for name, row in req_ctrl._external_runs(record).items():
        evidence.append(Evidence(id=f"external:applied:{name}", detail=f"{row['physical_target_key']} {row['expected_version']} → {row['after_version']}"))
    for row in req_ctrl.publication_rows(requirement_id):
        evidence.append(Evidence(id=f"external:publication:{row['pub_id']}", detail=f"{row['destination_id']} v{row['pub_version']} {row['status']}"))

    # Requirement event log
    req_event_log = EventLog(req_ctrl.event_log_path(requirement_id), run_id=requirement_id)
    req_events = req_event_log.read_since()
    for event in req_events:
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
                id=f"req:event:{event.seq}",
                step=event.step_key,
                event_seq=event.seq,
                detail=redact_text(f"{event.event_type} {event.payload}")[:650],
            )
        )

    # Requirement analysis invocations
    analysis_store = SqliteStateStore(req_ctrl.store.db_path)
    analysis_calls = analysis_store.list_invocations(requirement_id)
    for call in analysis_calls:
        inv_id = call["invocation_id"]
        detail = redact_text(
            f"{call['role_name']} {call.get('prompt_id') or ''} · "
            f"{call.get('trigger_reason')} · {call['exit_reason']} · "
            f"{call['duration_ms']}ms · 输入 Token {call.get('input_tokens')} · "
            f"输出 Token {call.get('output_tokens')} · {call.get('error_summary') or ''}"
        )[:600]
        evidence.append(
            Evidence(
                id=f"req:call:{inv_id}",
                invocation_id=inv_id,
                step=call["step_key"],
                detail=detail,
            )
        )

    # Repository progress & orchestration evidence
    progress_by_repo = {item.repo_id: item for item in status.repositories}
    for progress in status.repositories:
        evidence.append(
            Evidence(
                id=f"repo:{progress.repo_id}",
                detail=redact_text(
                    f"repo={progress.repo_id} · status={progress.status} · "
                    f"stage={progress.current_stage or '-'} · pause={progress.pause_kind or '-'} · "
                    f"{progress.detail}"
                )[:650],
            )
        )

    if plan and plan.dependencies:
        for dep in plan.dependencies:
            prod = progress_by_repo.get(dep.producer)
            cons = progress_by_repo.get(dep.consumer)
            prod_state = prod.status if prod else "UNKNOWN"
            cons_state = cons.status if cons else "UNKNOWN"
            evidence.append(
                Evidence(
                    id=f"dep:{dep.producer}->{dep.consumer}",
                    detail=redact_text(
                        f"依赖 {dep.producer}({prod_state}) -> {dep.consumer}({cons_state})"
                        + (
                            f" · 上游已验证提交 {prod.verified_commit_sha[:10]}"
                            if prod and prod.verified_commit_sha
                            else " · 上游尚未产出已验证提交"
                        )
                    )[:650],
                )
            )

    # Cross-repo integration evidence
    integration_summary: list[str] = []
    required_ac_ids = (
        {ac.id for ac in plan.acceptance if ac.scope == "integration" and ac.required}
        if plan
        else set()
    )
    req_int_total = 0
    req_int_passed = 0
    req_int_failed = 0
    req_int_pending = 0
    for check in status.integration:
        is_required = check.ac_id in required_ac_ids or not required_ac_ids
        if is_required:
            req_int_total += 1
            if check.status == "passed":
                req_int_passed += 1
            elif check.status == "failed":
                req_int_failed += 1
            else:
                req_int_pending += 1
        ev = check.evidence
        detail = redact_text(
            f"status={check.status} · 期望版本={check.expected_versions}"
            + (
                f" · 实测版本={ev.versions} · passed={ev.passed} · {ev.details}"
                if ev is not None
                else " · 尚未提交联调证据"
            )
        )[:800]
        evidence.append(Evidence(id=f"int:{check.ac_id}", detail=detail))
        integration_summary.append(f"{check.ac_id}: {check.status}")

    # Collect per-repo Run bundles
    target_repo_ids: list[str] = []
    if plan:
        for planned in plan.repositories:
            if planned.role == "write" and planned.repo_id not in target_repo_ids:
                target_repo_ids.append(planned.repo_id)
    for repo_id in record.run_ids:
        if repo_id not in target_repo_ids:
            target_repo_ids.append(repo_id)

    runs: list[ReviewRun] = []
    configurations: dict[str, ConfigurationSnapshot] = {}
    stats_by_repo: dict[str, RunStats] = {}
    truncated: dict[str, int] = {}
    source_revisions: list[str] = []

    for repo_id in target_repo_ids:
        run_id = record.run_ids.get(repo_id)
        repo = frozen_repos.get(repo_id)
        ctrl = req_ctrl._controller(repo) if repo is not None else None
        if not run_id or ctrl is None or ctrl.store.get_run(run_id) is None:
            project_id = make_project_id(repo.path) if repo is not None else None
            runs.append(
                ReviewRun(
                    repo_id=repo_id,
                    run_id=None,
                    project_id=project_id,
                    run_revision=None,
                    status="NOT_STARTED",
                    source_revision=None,
                    metrics=[],
                )
            )
            continue

        bundle = collect_run_evidence(
            ctrl, run_id, repo_id=repo_id, max_trace_items=limit
        )
        runs.append(bundle.run)
        evidence.extend(bundle.evidence)
        stats_by_repo[repo_id] = bundle.stats
        if bundle.configuration is not None:
            configurations[repo_id] = bundle.configuration
        if bundle.truncated > 0:
            truncated[repo_id] = bundle.truncated
        if bundle.run.source_revision and bundle.run.source_revision not in source_revisions:
            source_revisions.append(bundle.run.source_revision)

    # Aggregate deterministic metrics across repositories
    total_repos = len(runs)
    completed_repos = [r.repo_id for r in runs if r.status == "COMPLETED"]
    failed_repos = [r.repo_id for r in runs if r.status in ("FAILED", "ESCALATED", "CANCELED")]
    not_started_repos = [r.repo_id for r in runs if r.status == "NOT_STARTED"]
    repo_parts = [f"{len(completed_repos)}/{total_repos} 仓完成"]
    if failed_repos:
        repo_parts.append(f"{len(failed_repos)} 仓失败（{'、'.join(failed_repos)}）")
    if not_started_repos:
        repo_parts.append(f"{len(not_started_repos)} 仓未启动（{'、'.join(not_started_repos)}）")

    total_retries = sum(s.retries for s in stats_by_repo.values())
    total_rollbacks = sum(s.rollbacks for s in stats_by_repo.values())
    total_escalations = sum(s.escalations for s in stats_by_repo.values())
    total_rework = total_retries + total_rollbacks
    rework_duration_ms = sum(s.retry_duration_ms for s in stats_by_repo.values())
    top_rework_repo = (
        max(stats_by_repo.items(), key=lambda pair: pair[1].retries + pair[1].rollbacks)
        if stats_by_repo
        else None
    )
    retry_text = f"{total_rework} 次"
    if total_rework > 0 and top_rework_repo and (top_rework_repo[1].retries + top_rework_repo[1].rollbacks) > 0:
        rework_parts = []
        if total_rollbacks > 0:
            rework_parts.append(f"跨阶段打回 {total_rollbacks} 轮")
        if total_escalations > 0:
            rework_parts.append(f"门禁拦截 {total_escalations} 次")
        if total_retries > 0:
            rework_parts.append(f"单步重试 {total_retries} 次")
        detail_str = "，".join(rework_parts) if rework_parts else f"最多：{top_rework_repo[0]}"
        retry_text += f"（{detail_str}）"

    total_duration_ms = sum(s.total_duration_ms for s in stats_by_repo.values()) + sum(
        int(c.get("duration_ms") or 0) for c in analysis_calls
    )
    total_tokens = sum(s.total_tokens for s in stats_by_repo.values()) + sum(
        int(c.get("input_tokens") or 0) + int(c.get("output_tokens") or 0) for c in analysis_calls
    )
    analysis_token_calls = sum(
        any(c.get(k) is not None for k in ("input_tokens", "output_tokens")) for c in analysis_calls
    )
    token_calls = sum(s.token_calls for s in stats_by_repo.values()) + analysis_token_calls
    total_calls = sum(s.total_calls for s in stats_by_repo.values()) + len(analysis_calls)
    token_text = (
        f"{format_tokens_short(total_tokens)}（{total_calls} 次调用）" if token_calls else "未上报"
    )

    # Aggregate role breakdown across analysis + all repos
    role_acc: dict[str, dict[str, int]] = {}
    for c in analysis_calls:
        rk = str(c.get("role_name") or "analyst")
        b = role_acc.setdefault(rk, {"calls": 0, "duration_ms": 0, "tokens": 0})
        b["calls"] += 1
        b["duration_ms"] += int(c.get("duration_ms") or 0)
        b["tokens"] += int(c.get("input_tokens") or 0) + int(c.get("output_tokens") or 0)
    for s in stats_by_repo.values():
        for rk, vals in (s.by_role or {}).items():
            b = role_acc.setdefault(rk, {"calls": 0, "duration_ms": 0, "tokens": 0})
            b["calls"] += vals.get("calls", 0)
            b["duration_ms"] += vals.get("duration_ms", 0)
            b["tokens"] += vals.get("tokens", 0)
    role_breakdown = [
        RoleBreakdown(
            role=rk,
            label=ROLE_LABELS.get(rk, rk),
            calls=vals["calls"],
            duration_ms=vals["duration_ms"],
            tokens=vals["tokens"],
        )
        for rk, vals in sorted(role_acc.items(), key=lambda item: item[1]["duration_ms"], reverse=True)
    ]

    metrics = [
        Metric(label="仓库完成情况", value="，".join(repo_parts)),
    ]
    if status.integration:
        metrics.append(
            Metric(
                label="跨仓联调",
                value=f"必选 {req_int_total} 项，通过 {req_int_passed}，失败 {req_int_failed}，待联调 {req_int_pending}",
            )
        )
    metrics.extend(
        [
            Metric(label="重试或返工", value=retry_text),
            Metric(label="累计调用耗时", value=format_duration_cn(total_duration_ms / 1000)),
            Metric(label="Token", value=token_text),
        ]
    )

    start_ts = _parse_iso(record.approved_at) or _parse_iso(record.created_at)
    end_candidates = [
        ts for ts in (_parse_iso(s.updated_at) for s in stats_by_repo.values()) if ts is not None
    ]
    span_sec = 0.0
    if start_ts and end_candidates:
        span_sec = max(0.0, (max(end_candidates) - start_ts).total_seconds())
        metrics.append(Metric(label="需求总跨度", value=format_duration_cn(span_sec)))

    dep_wait, hitl_wait = _compute_wait_seconds(req_events)
    ai_sec = total_duration_ms / 1000.0
    human_wait_sec = max(hitl_wait, max(0.0, span_sec - ai_sec)) if span_sec > 0 else hitl_wait
    if dep_wait > 0 or hitl_wait > 0:
        metrics.append(
            Metric(
                label="人工与依赖等待",
                value=f"依赖等待 {format_duration_cn(dep_wait)}，人工等待 {format_duration_cn(human_wait_sec)}",
            )
        )

    timing_summary: dict[str, float | int] = {
        "ai_duration_ms": total_duration_ms,
        "wall_sec": round(span_sec, 1),
        "human_wait_sec": round(human_wait_sec, 1),
        "rework_duration_ms": rework_duration_ms,
        "rollbacks": total_rollbacks,
        "escalations": total_escalations,
        "retries": total_retries,
        "total_tokens": total_tokens,
        "total_calls": total_calls,
    }

    analysis_config = read_configuration(req_ctrl.analysis_configuration_path(requirement_id))
    return RequirementBundle(
        runs=runs,
        metrics=metrics,
        evidence=evidence,
        configurations=configurations,
        analysis_configuration=analysis_config,
        prd_markdown=prd_markdown,
        plan_yaml=plan_yaml,
        source_revisions=source_revisions,
        previous_requirement_id=record.previous_requirement_id,
        truncated=truncated,
        integration_summary=integration_summary,
        role_breakdown=role_breakdown,
        timing_summary=timing_summary,
    )
