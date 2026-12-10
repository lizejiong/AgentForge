"""Post-run scoring and reviewable repository configuration changes."""

from __future__ import annotations

import fcntl
import hashlib
import json
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import BaseModel

from agentforge.config.loader import CONFIG_REL_PATH
from agentforge.config.schema import ALL_ROLES, AgentForgeConfig
from agentforge.kernel.redactor import redact_text

if TYPE_CHECKING:
    from agentforge.control.models import RunSnapshot

EVALUATED_STATUSES = {"COMPLETED", "FAILED", "CANCELED", "ESCALATED"}
RETRY_REASONS = {
    "schema_retry",
    "plan_retry",
    "self_heal",
    "rework",
    "triage_fix",
    "rereview",
    "cr_fix",
    "conflict",
}
EXPECTED_ARTIFACTS = {
    "stage2": ("spec/spec-bundle.yaml", "impl/tasks.yaml", "impl/change-bundle.yaml"),
    "stage3": ("verify/findings.yaml", "verify/test-report.yaml", "verify/acceptance-report.yaml"),
}


class Bottleneck(BaseModel):
    step: str
    role: str
    retries: int
    failures: int
    duration_ms: int
    tokens: int
    triggers: list[str]
    prompt_ids: list[str]
    error: str | None = None


class Optimization(BaseModel):
    id: str
    target: str
    step: str
    addition: str


class RunEvaluation(BaseModel):
    score: int
    points: dict[str, int]
    retries: int
    duration_ms: int
    tokens: int | None
    token_calls_reported: int
    invocation_count: int
    expected_artifacts: list[str]
    present_artifacts: list[str]
    stopped_at: str | None
    stop_reason: str | None
    bottlenecks: list[Bottleneck]
    suggestions: list[Optimization]


def _tokens(call: dict[str, Any]) -> int:
    return sum(call.get(key) or 0 for key in ("input_tokens", "output_tokens"))


def evaluate_run(
    snapshot: RunSnapshot, config: AgentForgeConfig, *, config_revision: str
) -> RunEvaluation:
    groups = defaultdict(list)
    for call in snapshot.invocations:
        groups[(call["step_key"], call["role_name"])].append(call)

    bottlenecks = []
    for (step, role), calls in groups.items():
        retries = sum(
            call.get("trigger_reason") in RETRY_REASONS or (call.get("attempt") or 1) > 1
            for call in calls
        )
        bottlenecks.append(
            Bottleneck(
                step=step,
                role=role,
                retries=retries,
                failures=sum(call["exit_reason"] in {"failed", "timeout"} for call in calls),
                duration_ms=sum(call["duration_ms"] for call in calls),
                tokens=sum(map(_tokens, calls)),
                triggers=sorted(
                    {
                        call["trigger_reason"]
                        for call in calls
                        if call.get("trigger_reason") in RETRY_REASONS
                    }
                ),
                prompt_ids=sorted({call["prompt_id"] for call in calls if call.get("prompt_id")}),
                error=next(
                    (
                        redact_text(call["error_summary"])[:250]
                        for call in reversed(calls)
                        if call.get("error_summary")
                    ),
                    None,
                ),
            )
        )
    bottlenecks.sort(
        key=lambda row: (row.failures + row.retries, row.duration_ms, row.tokens), reverse=True
    )
    retries = sum(row.retries for row in bottlenecks)
    token_calls = sum(
        call.get("input_tokens") is not None or call.get("output_tokens") is not None
        for call in snapshot.invocations
    )
    tokens = sum(map(_tokens, snapshot.invocations)) if token_calls else None
    duration = snapshot.cost.total_duration_ms
    expected = [path for stage in snapshot.planned_stages for path in EXPECTED_ARTIFACTS[stage]]
    present = [path for path in expected if path in snapshot.artifacts_list]
    artifact_points = round(30 * len(present) / max(1, len(expected)))
    if snapshot.status == "COMPLETED" and snapshot.report_valid is not False:
        artifact_points += 20

    # Fixed reference budgets per stage. Partial usage cannot establish token efficiency.
    stages = max(1, len(snapshot.planned_stages))
    points = {
        "retries": max(0, 20 - 4 * retries),
        "duration": max(0, 15 - duration // (60_000 * stages)),
        "tokens": max(0, 15 - tokens // (10_000 * stages))
        if tokens is not None and token_calls == len(snapshot.invocations)
        else 0,
        "artifacts": artifact_points,
    }
    if not snapshot.invocations:
        points["retries"] = points["duration"] = 0

    suggestions = []
    seen = set()
    for row in bottlenecks[:3]:
        role = row.role
        if role not in ALL_ROLES:
            continue
        role_cfg = config.agent.roles.get(role)
        rules = (role_cfg.rules or []) if role_cfg else []
        prompt = (role_cfg.prompt or "") if role_cfg else ""
        candidates = []
        if "schema_retry" in row.triggers:
            candidates.append(
                (
                    "prompt",
                    "提交结构化结果前，逐项核对当前输出契约的必填字段、类型和枚举；仅在最终回复中返回契约要求的结果。",
                )
            )
        if set(row.triggers) & {"self_heal", "rework", "triage_fix", "cr_fix", "conflict"}:
            candidates.append(
                (
                    "rules",
                    "返工时先定位首次失败的检查及其证据，围绕该失败做最小修复，并复跑对应检查验证结果。",
                )
            )
        if "plan_retry" in row.triggers:
            candidates.append(
                (
                    "prompt",
                    "提交任务计划前，核对每条必选验收条件是否有对应任务和可执行的验证步骤，并检查任务依赖是否成环。",
                )
            )
        if row.duration_ms >= 300_000 or row.tokens >= 50_000:
            candidates.append(
                (
                    "prompt",
                    "先根据当前步骤的验收条件清点已有证据，再只读取相关文件；已有证据可复用时，避免重复扫描或生成相同内容。",
                )
            )

        for field, addition in candidates:
            target = f"agent.roles.{role}.{field}"
            current = rules if field == "rules" else prompt.split("\n\n")
            key = (target, addition)
            if key in seen or addition in current:
                continue
            seen.add(key)
            identity = json.dumps(
                [snapshot.run_id, snapshot.updated_at, config_revision, target, current, addition]
            )
            suggestions.append(
                Optimization(
                    id=hashlib.sha256(identity.encode()).hexdigest(),
                    target=target,
                    step=row.step,
                    addition=addition,
                )
            )

    stop_reason = None
    if snapshot.status != "COMPLETED":
        reason = (
            snapshot.pause_context.get("message")
            or snapshot.pause_context.get("error")
            or snapshot.pause_reason
        )
        if isinstance(reason, str):
            stop_reason = redact_text(reason)[:400]

    return RunEvaluation(
        score=sum(points.values()),
        points=points,
        retries=retries,
        duration_ms=duration,
        tokens=tokens,
        token_calls_reported=token_calls,
        invocation_count=len(snapshot.invocations),
        expected_artifacts=expected,
        present_artifacts=present,
        stopped_at=None
        if snapshot.status == "COMPLETED"
        else f"{snapshot.current_stage} / {snapshot.current_step}",
        stop_reason=stop_reason,
        bottlenecks=bottlenecks[:3],
        suggestions=suggestions,
    )


def config_path(repo: Path) -> Path:
    path = repo / CONFIG_REL_PATH
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("项目配置必须位于仓库的 .agentforge/config.yaml。")
    return path


def read_repo_config(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


@contextmanager
def config_lock(path: Path) -> Iterator[None]:
    state = path.parent / "state"
    state.mkdir(parents=True, exist_ok=True)
    with (state / "optimization.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def write_optimization(
    path: Path, original: bytes, config: AgentForgeConfig, suggestion: Optimization
) -> None:
    raw = yaml.safe_load(original) or {}
    _, _, role, field = suggestion.target.split(".")
    effective = config.agent.roles.get(role)
    block = raw.setdefault("agent", {}).setdefault("roles", {}).setdefault(role, {})
    if field == "rules":
        block[field] = [*((effective.rules or []) if effective else []), suggestion.addition]
    else:
        old = (effective.prompt or "").strip() if effective else ""
        block[field] = "\n\n".join(filter(None, (old, suggestion.addition)))

    content = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as handle:
        temp = Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            if read_repo_config(path) != original:
                raise ValueError("项目配置已变化，请刷新后重新确认。")
            if path.exists():
                temp.chmod(path.stat().st_mode & 0o777)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
