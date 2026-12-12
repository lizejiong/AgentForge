"""Versioned AgentForge configuration shared by the local console and CLI."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from agentforge.config.loader import (
    CONFIG_REL_PATH,
    default_global_config_path,
    load_config_with_layers,
)
from agentforge.config.roles import RoleResolver
from agentforge.config.schema import ALL_ROLES, GuardrailsConfig, RoleConfig
from agentforge.kernel.store import utc_now_iso
from agentforge.prompts.guidance import GUIDANCE

Value = str | list[str] | int | float | None
FIELDS = frozenset(GuardrailsConfig.model_fields) - {"hitl_mode"}
REQUIREMENT_CONFIG_TARGETS = frozenset({"roles.analyst.rules"})
SHARED = "shared"
logger = logging.getLogger(__name__)


def fingerprint(data: object) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


class PublishedValue(BaseModel):
    revision: int = 0
    value: Value


class ConfigurationSnapshot(BaseModel):
    values: dict[str, PublishedValue]
    role_prompts: dict[str, str] = Field(default_factory=dict)

    def apply(self, resolver: RoleResolver) -> RoleResolver:
        config = resolver.config.model_copy(deep=True)
        config.guardrails = self.guardrails(config.guardrails)
        for role in ALL_ROLES:
            entry = self.values.get(f"roles.{role}.rules")
            if entry and isinstance(entry.value, list):
                config.agent.roles.setdefault(role, RoleConfig()).rules = entry.value
        return resolver.with_frozen_config(config, self.role_prompts)

    def guardrails(self, original: GuardrailsConfig) -> GuardrailsConfig:
        raw = original.model_dump()
        for name in FIELDS:
            if entry := self.values.get(f"steps.{name}"):
                raw[name] = entry.value
        return GuardrailsConfig.model_validate(raw)


def validate_change(target: str, value: Value) -> None:
    if target.startswith("prompts.") and target.removeprefix("prompts.") in GUIDANCE:
        if isinstance(value, str) and value.strip() and len(value) <= 8000:
            return
    if target in {f"roles.{role}.rules" for role in ALL_ROLES}:
        if (
            isinstance(value, list)
            and len(value) <= 100
            and all(isinstance(s, str) and s.strip() and len(s) <= 2000 for s in value)
        ):
            return
    if target.startswith("steps."):
        name = target.removeprefix("steps.")
        if name in FIELDS and (value is None or type(value) in {int, float}):
            GuardrailsConfig.model_validate({name: value}, strict=True)
            return
    raise ValueError("配置目标或值不受支持。")


class ReviewDatabase:
    def __init__(self, path: Path | None = None):
        configured = os.environ.get("AGENTFORGE_REVIEW_DB")
        self._initialized = False
        self.path = path or (
            Path(configured).expanduser().resolve()
            if configured
            else default_global_config_path().with_name("run-reviews.db")
        )

    def _initialize(self, conn: sqlite3.Connection) -> None:
        if self._initialized:
            return
        if conn.execute("PRAGMA user_version").fetchone()[0] < 3:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS versions (
                    revision INTEGER PRIMARY KEY, scope TEXT NOT NULL, target TEXT NOT NULL,
                    value TEXT, created_at TEXT NOT NULL, review_id TEXT, suggestion_id TEXT
                );
                CREATE INDEX IF NOT EXISTS version_targets ON versions(scope, target, revision);
                CREATE TABLE IF NOT EXISTS reviews (
                    id TEXT PRIMARY KEY,
                    subject_kind TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    report TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS reviews_by_subject
                    ON reviews(subject_kind, subject_id, created_at);
                CREATE TABLE IF NOT EXISTS review_runs (
                    review_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    repo_id TEXT NOT NULL,
                    PRIMARY KEY (review_id, run_id)
                );
                CREATE INDEX IF NOT EXISTS review_runs_by_run ON review_runs(run_id, review_id);
                CREATE TABLE IF NOT EXISTS actions (
                    review_id TEXT NOT NULL, suggestion_id TEXT NOT NULL, action TEXT NOT NULL,
                    result TEXT NOT NULL, PRIMARY KEY(review_id, suggestion_id, action)
                );
                CREATE TABLE IF NOT EXISTS migrated_projects (project_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS legacy_project_config (
                    project_id TEXT PRIMARY KEY, baseline TEXT NOT NULL, last_warning TEXT
                );
                PRAGMA user_version=3;
                COMMIT;
            """)
        self._initialized = True

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            self._initialize(conn)
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def migrate(self, resolver: RoleResolver, project_id: str) -> None:
        """Import legacy overrides once and flag later attempts to edit them in YAML."""
        lookup = "SELECT baseline, last_warning FROM legacy_project_config WHERE project_id=?"
        values = _legacy_values(resolver)
        current = {key: fingerprint(value) for key, value in values.items()}
        with self.transaction(write=False) as conn:
            legacy = conn.execute(lookup, (project_id,)).fetchone()
        if legacy is not None and _legacy_warning(legacy, current) == legacy["last_warning"]:
            return

        changed = []
        with self.transaction() as conn:
            legacy = conn.execute(lookup, (project_id,)).fetchone()
            if legacy is None:
                migrated = conn.execute(
                    "SELECT 1 FROM migrated_projects WHERE project_id=?", (project_id,)
                ).fetchone()
                baseline = dict(current)
                if migrated:
                    # Backfill the baseline from import records written before this schema upgrade.
                    for row in conn.execute(
                        """
                        SELECT target, value FROM versions
                        WHERE scope=? AND review_id IS NULL AND suggestion_id IS NULL
                        AND value IS NOT NULL ORDER BY revision
                    """,
                        (project_id,),
                    ):
                        baseline[row["target"]] = fingerprint(json.loads(row["value"]))
                else:
                    existing = {
                        row["target"]
                        for row in conn.execute(
                            "SELECT DISTINCT target FROM versions WHERE scope=?", (project_id,)
                        )
                    }
                    for target in sorted(values.keys() - existing):
                        self.publish(conn, project_id, target, values[target], None, None)
                    conn.execute("INSERT INTO migrated_projects VALUES (?)", (project_id,))
                conn.execute(
                    "INSERT INTO legacy_project_config VALUES (?, ?, NULL)",
                    (project_id, json.dumps(baseline)),
                )
                legacy = conn.execute(lookup, (project_id,)).fetchone()
            warning = _legacy_warning(legacy, current)
            if warning != legacy["last_warning"]:
                conn.execute(
                    "UPDATE legacy_project_config SET last_warning=? WHERE project_id=?",
                    (warning, project_id),
                )
                baseline = json.loads(legacy["baseline"])
                changed = sorted(
                    key for key, value in current.items() if baseline.get(key) != value
                )
        if changed:
            logger.warning(
                "项目 %s 的旧 YAML 受管配置已改动，运行继续使用 AgentForge 中发布的版本。请在 AgentForge 管理：%s",
                project_id,
                ", ".join(changed),
            )

    @staticmethod
    def active(
        conn: sqlite3.Connection, scope: str | None = None
    ) -> dict[tuple[str, str], PublishedValue]:
        entries = conn.execute(
            """
            SELECT v.* FROM versions v JOIN (
                SELECT MAX(revision) AS revision FROM versions
                WHERE (? IS NULL OR scope IN ('shared', ?)) GROUP BY scope, target
            ) h ON v.revision = h.revision WHERE v.value IS NOT NULL
        """,
            (scope, scope),
        )
        active = {}
        for row in entries:
            value = json.loads(row["value"])
            # Previous builds represented an inherited value with a marker.
            if not isinstance(value, dict):
                active[(row["scope"], row["target"])] = PublishedValue(
                    revision=row["revision"], value=value
                )
        return active

    @staticmethod
    def publish(
        conn: sqlite3.Connection,
        scope: str,
        target: str,
        value: Value,
        review_id: str | None,
        suggestion_id: str | None,
        *,
        clear: bool = False,
    ) -> int:
        cursor = conn.execute(
            """
            INSERT INTO versions (scope, target, value, created_at, review_id, suggestion_id)
            VALUES (?, ?, ?, ?, ?, ?)
        """,
            (
                scope,
                target,
                None if clear else json.dumps(value, ensure_ascii=False),
                utc_now_iso(),
                review_id,
                suggestion_id,
            ),
        )
        return int(cursor.lastrowid)

    def snapshot(
        self,
        resolver: RoleResolver,
        project_id: str,
        *,
        conn: sqlite3.Connection | None = None,
        exclude: tuple[str, str] | None = None,
    ) -> ConfigurationSnapshot:
        if conn is not None:
            published = self.active(conn, project_id)
        elif self.path.is_file():
            with self.transaction(write=False) as tx:
                published = self.active(tx, project_id)
        else:
            published = {}
        if exclude is not None:
            published.pop(exclude, None)
        baseline, _, _ = load_config_with_layers(resolver.repo_root, organization_only=True)
        defaults = {f"prompts.{key}": value for key, value in GUIDANCE.items()}
        defaults.update(
            {
                f"roles.{key}.rules": baseline.agent.roles.get(key, RoleConfig()).rules
                for key in ALL_ROLES
            }
        )
        defaults.update({f"steps.{key}": getattr(baseline.guardrails, key) for key in FIELDS})
        values = {
            key: published.get(
                (project_id, key), published.get((SHARED, key), PublishedValue(value=value))
            )
            for key, value in defaults.items()
        }
        resolved = resolver.resolve_all(load_skills=False)
        return ConfigurationSnapshot(
            values=values, role_prompts={key: role.prompt_text for key, role in resolved.items()}
        )


def _legacy_targets(resolver: RoleResolver) -> set[str]:
    """Targets already overridden by a repository or requirement before managed versions."""
    targets = set()
    for layer in ("project", "repo"):
        roles = resolver.layer_agent_dicts.get(layer, {}).get("roles") or {}
        targets.update(
            f"roles.{key}.rules"
            for key, block in roles.items()
            if isinstance(block, dict) and "rules" in block
        )
    if resolver.repo_root is not None:
        path = resolver.repo_root / CONFIG_REL_PATH
        if path.is_file():
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            targets.update(f"steps.{key}" for key in (raw.get("guardrails") or {}) if key in FIELDS)
    return targets


def _legacy_values(resolver: RoleResolver) -> dict[str, Value]:
    values = {}
    for target in _legacy_targets(resolver):
        _, name, *_ = target.split(".")
        values[target] = (
            list(resolver.resolve(name, load_skills=False).rules)
            if target.startswith("roles.")
            else getattr(resolver.config.guardrails, name)
        )
    return values


def _legacy_warning(row: sqlite3.Row, current: dict[str, str]) -> str | None:
    baseline = json.loads(row["baseline"])
    changed = {key: value for key, value in current.items() if baseline.get(key) != value}
    return fingerprint(changed) if changed else None
