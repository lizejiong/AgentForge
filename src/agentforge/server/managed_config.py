"""Managed runtime configuration endpoints (31 review-managed targets + lightweight history)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from agentforge.config.loader import load_config_with_layers
from agentforge.config.schema import ALL_ROLES, RoleConfig
from agentforge.control.resolver import make_project_id
from agentforge.prompts.guidance import GUIDANCE
from agentforge.requirements.controller import RequirementController
from agentforge.reviews.versions import FIELDS, SHARED, ReviewDatabase, Value, validate_change


@dataclass(frozen=True)
class TargetMeta:
    target: str
    group: str  # "roles" | "steps" | "prompts"
    label: str
    description: str
    value_type: str  # "string_list" | "int" | "float_nullable" | "text"
    stage: str | None = None
    unit: str | None = None
    min_value: float | None = None
    max_value: float | None = None


_ROLE_LABELS: dict[str, tuple[str, str]] = {
    "analyst": ("需求分析 · 附加规则", "多仓需求拆解、PRD 生成与审阅修订时的附加约束"),
    "planner": ("任务规划 · 附加规则", "澄清与 Task DAG 拆解时的附加约束"),
    "coder": ("业务编码 · 附加规则", "任务实现与返工修复时的附加编码约束"),
    "fixer": ("定点修复 · 附加规则", "CR 缺陷修复、解冲突与测试定位修复时的附加约束"),
    "testgen": ("测试生成 · 附加规则", "按 AC 补齐单测与集成测试时的附加约束"),
    "reviewer": ("代码审查 · 附加规则", "Code Review、复审与失败分诊时的附加审查规则"),
    "auditor": ("准出审计 · 附加规则", "结合测试证据做最终 AC 审定时的附加规则"),
}

_STEP_META: dict[str, tuple[str, str, str, str, float | None, float | None]] = {
    "max_parallel_worktrees": (
        "最大并行 Worktree 数",
        "同一波次允许并行执行的任务数量上限",
        "int",
        "个",
        1,
        8,
    ),
    "step_timeout_sec": (
        "单步执行超时",
        "单个 Agent 步骤的最长允许运行时间",
        "int",
        "秒",
        10,
        None,
    ),
    "command_timeout_sec": (
        "本地命令超时",
        "构建、lint、单测等本地命令的最长执行时间",
        "int",
        "秒",
        5,
        None,
    ),
    "max_budget_usd": (
        "单次运行预算上限",
        "留空表示不限制；超出预算后自动暂停",
        "float_nullable",
        "USD",
        0.01,
        None,
    ),
    "max_task_self_heal": (
        "任务自愈重试上限",
        "单任务自检失败后自动修复的最大次数",
        "int",
        "次",
        0,
        None,
    ),
    "max_td_verify_revisions": (
        "技术设计核验修订上限",
        "Stage 1 技术设计核验不通过时的最大修订次数",
        "int",
        "次",
        0,
        None,
    ),
    "max_plan_gate_retries": (
        "计划门禁重试上限",
        "Task DAG 计划校验未通过时的最大重试次数",
        "int",
        "次",
        0,
        None,
    ),
    "max_schema_self_heal": (
        "结构化输出自愈上限",
        "Agent 返回 JSON 不符合 Schema 时的最大重试次数",
        "int",
        "次",
        0,
        None,
    ),
    "max_merge_conflict_retries": (
        "合并冲突重试上限",
        "任务分支合并冲突时的自动解冲突重试次数",
        "int",
        "次",
        0,
        None,
    ),
    "max_cr_fix_rounds": (
        "CR 修复最大轮次",
        "Stage 3 代码审查与定点修复循环的最大轮次",
        "int",
        "轮",
        0,
        None,
    ),
    "max_triage_rounds": (
        "测试分诊最大轮次",
        "测试失败后根因分诊与修复的最大轮次",
        "int",
        "轮",
        0,
        None,
    ),
    "max_cross_stage_rollbacks": (
        "跨阶段回退上限",
        "Stage 3 回退到 Stage 2 返工的最大次数",
        "int",
        "次",
        0,
        None,
    ),
    "max_same_error_repeats": (
        "相同错误熔断阈值",
        "连续出现相同错误达到该次数后停止重试",
        "int",
        "次",
        2,
        None,
    ),
}

_PROMPT_META: dict[str, tuple[str, str, str]] = {
    "stage2.clarify": ("Stage 2 · 需求澄清", "stage2", "进入任务规划前的仓库调研与问题澄清指导"),
    "stage2.plan_dag": ("Stage 2 · Task DAG 拆解", "stage2", "拆解任务粒度、依赖与输出结构的指导"),
    "stage2.task_coding": ("Stage 2 · 任务编码实现", "stage2", "并行任务编码时的通用实现要求"),
    "stage2.merge_conflict": ("Stage 2 · 合并冲突解决", "stage2", "解决集成分支冲突时的保留原则"),
    "stage2.rework": ("Stage 2 · 门禁失败返工", "stage2", "BASIC 检查或 Diff Gate 未通过时的返工指导"),
    "stage3.code_review": ("Stage 3 · 代码审查", "stage3", "独立 Code Review 的检查维度与重点"),
    "stage3.fix_finding": ("Stage 3 · CR 缺陷修复", "stage3", "针对必修 Finding 进行定点修复的指导"),
    "stage3.rereview": ("Stage 3 · 复审闭环", "stage3", "核验修复 Diff 是否关闭 Finding 的复审要求"),
    "stage3.testgen": ("Stage 3 · 自动化测试生成", "stage3", "按 AC 补齐单测与集成测试的生成指导"),
    "stage3.triage": ("Stage 3 · 测试失败分诊", "stage3", "测试失败时的只读根因定位指导"),
    "stage3.audit": ("Stage 3 · 准出审计", "stage3", "结合 CR 与测试报告做最终 AC 审定的指导"),
}


def _build_catalog() -> list[TargetMeta]:
    catalog: list[TargetMeta] = []
    for role in ALL_ROLES:
        label, desc = _ROLE_LABELS[role]
        catalog.append(
            TargetMeta(
                target=f"roles.{role}.rules",
                group="roles",
                label=label,
                description=desc,
                value_type="string_list",
            )
        )
    # Preserve logical ordering for steps
    for field_name in _STEP_META:
        if field_name not in FIELDS:
            continue
        label, desc, value_type, unit, min_val, max_val = _STEP_META[field_name]
        catalog.append(
            TargetMeta(
                target=f"steps.{field_name}",
                group="steps",
                label=label,
                description=desc,
                value_type=value_type,
                unit=unit,
                min_value=min_val,
                max_value=max_val,
            )
        )
    for key in _PROMPT_META:
        if key not in GUIDANCE:
            continue
        label, stage, desc = _PROMPT_META[key]
        catalog.append(
            TargetMeta(
                target=f"prompts.{key}",
                group="prompts",
                stage=stage,
                label=label,
                description=desc,
                value_type="text",
            )
        )
    return catalog


CATALOG: list[TargetMeta] = _build_catalog()
CATALOG_BY_TARGET: dict[str, TargetMeta] = {item.target: item for item in CATALOG}


class ManagedChangeItem(BaseModel):
    target: str
    value: Value = None
    reset: bool = False


class ManagedConfigBatchUpdate(BaseModel):
    scope: str = SHARED
    items: list[ManagedChangeItem] = Field(default_factory=list)


class ManagedRestoreBody(BaseModel):
    scope: str = SHARED
    revision: int | None = None


def _list_available_scopes(requirements: RequirementController) -> tuple[list[dict[str, Any]], dict[str, Path]]:
    scopes: list[dict[str, Any]] = [
        {"id": SHARED, "label": "共享默认（所有仓库生效）", "kind": "shared", "repo_path": None}
    ]
    repo_paths: dict[str, Path] = {}
    seen: set[str] = {SHARED}

    for proj in requirements.store.projects():
        for repo in proj.repositories:
            pid = make_project_id(repo.path)
            if pid in seen:
                continue
            seen.add(pid)
            repo_paths[pid] = repo.path
            scopes.append(
                {
                    "id": pid,
                    "label": f"{proj.name} / {repo.repo_id}",
                    "kind": "repo",
                    "repo_path": str(repo.path),
                }
            )

    for entry in requirements.workflow.resolver.list_projects():
        pid = entry.get("project_id", "")
        raw_path = entry.get("repo_root", "")
        if not pid or pid in seen:
            continue
        seen.add(pid)
        path = Path(raw_path) if raw_path else None
        if path is not None:
            repo_paths[pid] = path
        scopes.append(
            {
                "id": pid,
                "label": path.name if path else pid,
                "kind": "repo",
                "repo_path": raw_path or None,
            }
        )

    return scopes, repo_paths


def _baseline_defaults(repo_root: Path | None) -> dict[str, Value]:
    baseline, _, _ = load_config_with_layers(repo_root, organization_only=True)
    defaults: dict[str, Value] = {f"prompts.{key}": value for key, value in GUIDANCE.items()}
    for role in ALL_ROLES:
        defaults[f"roles.{role}.rules"] = list(baseline.agent.roles.get(role, RoleConfig()).rules)
    for field_name in FIELDS:
        defaults[f"steps.{field_name}"] = getattr(baseline.guardrails, field_name)
    return defaults


def _latest_meta_map(
    db: ReviewDatabase, scope: str
) -> dict[tuple[str, str], dict[str, Any]]:
    if not db.path.is_file():
        return {}
    with db.transaction(write=False) as conn:
        rows = conn.execute(
            """
            SELECT v.* FROM versions v JOIN (
                SELECT MAX(revision) AS revision FROM versions
                WHERE scope IN ('shared', ?) GROUP BY scope, target
            ) h ON v.revision = h.revision WHERE v.value IS NOT NULL
            """,
            (scope,),
        ).fetchall()
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        value = json.loads(row["value"])
        if isinstance(value, dict):
            continue
        result[(row["scope"], row["target"])] = {
            "revision": int(row["revision"]),
            "value": value,
            "created_at": row["created_at"],
            "review_id": row["review_id"],
            "source": "review" if row["review_id"] else "manual",
        }
    return result


def _build_managed_payload(
    db: ReviewDatabase, requirements: RequirementController, scope: str
) -> dict[str, Any]:
    scopes, repo_paths = _list_available_scopes(requirements)
    known_ids = {s["id"] for s in scopes}
    if scope != SHARED and scope not in known_ids:
        # Allow querying a valid project_id even if not currently registered in a business project
        scopes.append({"id": scope, "label": scope, "kind": "repo", "repo_path": None})

    defaults = _baseline_defaults(repo_paths.get(scope))
    active = _latest_meta_map(db, scope)

    items: list[dict[str, Any]] = []
    for meta in CATALOG:
        default_val = defaults.get(meta.target)
        shared_entry = active.get((SHARED, meta.target))
        scope_entry = active.get((scope, meta.target)) if scope != SHARED else shared_entry

        shared_val = shared_entry["value"] if shared_entry else default_val
        if scope == SHARED:
            effective_val = shared_val
            active_entry = shared_entry
            inherited_from = "scope" if shared_entry else "default"
            is_overridden = shared_entry is not None
        else:
            if scope_entry is not None:
                effective_val = scope_entry["value"]
                active_entry = scope_entry
                inherited_from = "scope"
                is_overridden = True
            elif shared_entry is not None:
                effective_val = shared_entry["value"]
                active_entry = shared_entry
                inherited_from = "shared"
                is_overridden = False
            else:
                effective_val = default_val
                active_entry = None
                inherited_from = "default"
                is_overridden = False

        items.append(
            {
                "target": meta.target,
                "group": meta.group,
                "stage": meta.stage,
                "label": meta.label,
                "description": meta.description,
                "value_type": meta.value_type,
                "unit": meta.unit,
                "min": meta.min_value,
                "max": meta.max_value,
                "default_value": default_val,
                "shared_value": shared_val,
                "effective_value": effective_val,
                "scope_override": scope_entry["value"] if scope_entry else None,
                "is_overridden": is_overridden,
                "inherited_from": inherited_from,
                "source": active_entry["source"] if active_entry else "default",
                "review_id": active_entry["review_id"] if active_entry else None,
                "revision": active_entry["revision"] if active_entry else 0,
                "updated_at": active_entry["created_at"] if active_entry else None,
            }
        )

    return {
        "scope": scope,
        "scopes": scopes,
        "items": items,
    }


def _coerce_value(target: str, value: Value) -> Value:
    meta = CATALOG_BY_TARGET.get(target)
    if meta is None:
        raise ValueError(f"不支持的配置项：{target}")
    if meta.value_type == "string_list":
        if not isinstance(value, list):
            raise ValueError("规则列表格式不正确。")
        return [s.strip() for s in value if isinstance(s, str) and s.strip()]
    if meta.value_type == "int":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("请输入整数。")
        iv = int(value)
        if iv != value:
            raise ValueError("请输入整数。")
        return iv
    if meta.value_type == "float_nullable":
        if value is None or value == "":
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("请输入有效数字或留空。")
        return float(value)
    if meta.value_type == "text":
        if not isinstance(value, str) or not value.strip():
            raise ValueError("提示词内容不能为空。")
        return value.strip()
    return value


def build_managed_config_router(
    requirements: RequirementController,
    db: ReviewDatabase | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/config/managed")
    database = db or ReviewDatabase()

    @router.get("")
    def get_managed_config(scope: str = Query(default=SHARED)):
        return _build_managed_payload(database, requirements, scope.strip() or SHARED)

    @router.put("")
    def update_managed_config(body: ManagedConfigBatchUpdate):
        scope = body.scope.strip() or SHARED
        if not body.items:
            return _build_managed_payload(database, requirements, scope)

        prepared: list[tuple[str, Value, bool]] = []
        for item in body.items:
            if item.target not in CATALOG_BY_TARGET:
                raise HTTPException(status_code=422, detail=f"不支持的配置项：{item.target}")
            if item.reset:
                prepared.append((item.target, None, True))
                continue
            try:
                coerced = _coerce_value(item.target, item.value)
                validate_change(item.target, coerced)
            except Exception as exc:
                raise HTTPException(
                    status_code=422, detail=f"{CATALOG_BY_TARGET[item.target].label}：{exc}"
                ) from exc
            prepared.append((item.target, coerced, False))

        with database.transaction() as conn:
            for target, val, is_reset in prepared:
                database.publish(conn, scope, target, val, None, None, clear=is_reset)

        return _build_managed_payload(database, requirements, scope)

    @router.get("/{target:path}/history")
    def get_managed_history(
        target: str,
        scope: str = Query(default=SHARED),
        limit: int = Query(default=10, ge=1, le=50),
    ):
        if target not in CATALOG_BY_TARGET:
            raise HTTPException(status_code=404, detail=f"未知配置项：{target}")
        clean_scope = scope.strip() or SHARED
        if not database.path.is_file():
            return {"scope": clean_scope, "target": target, "entries": []}

        with database.transaction(write=False) as conn:
            rows = conn.execute(
                """
                SELECT revision, scope, target, value, created_at, review_id, suggestion_id
                FROM versions
                WHERE scope = ? AND target = ?
                ORDER BY revision DESC
                LIMIT ?
                """,
                (clean_scope, target, limit),
            ).fetchall()

        entries = []
        for row in rows:
            raw_val = row["value"]
            parsed = json.loads(raw_val) if raw_val is not None else None
            # Skip legacy dict inheritance markers
            if isinstance(parsed, dict):
                parsed = None
                cleared = True
            else:
                cleared = raw_val is None
            entries.append(
                {
                    "revision": int(row["revision"]),
                    "scope": row["scope"],
                    "target": row["target"],
                    "value": parsed,
                    "cleared": cleared,
                    "source": "review" if row["review_id"] else "manual",
                    "review_id": row["review_id"],
                    "created_at": row["created_at"],
                }
            )
        return {"scope": clean_scope, "target": target, "entries": entries}

    @router.post("/{target:path}/restore")
    def restore_managed_target(target: str, body: ManagedRestoreBody):
        if target not in CATALOG_BY_TARGET:
            raise HTTPException(status_code=404, detail=f"未知配置项：{target}")
        clean_scope = body.scope.strip() or SHARED

        with database.transaction() as conn:
            if body.revision is None:
                database.publish(conn, clean_scope, target, None, None, None, clear=True)
            else:
                row = conn.execute(
                    "SELECT value FROM versions WHERE revision = ? AND scope = ? AND target = ?",
                    (body.revision, clean_scope, target),
                ).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="找不到指定的历史记录。")
                if row["value"] is None:
                    database.publish(conn, clean_scope, target, None, None, None, clear=True)
                else:
                    parsed = json.loads(row["value"])
                    if isinstance(parsed, dict):
                        database.publish(conn, clean_scope, target, None, None, None, clear=True)
                    else:
                        validate_change(target, parsed)
                        database.publish(conn, clean_scope, target, parsed, None, None)

        return _build_managed_payload(database, requirements, clean_scope)

    return router
