"""Versioned AgentForge configuration shared by the local console and CLI."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from agentforge.config.loader import CONFIG_REL_PATH, default_global_config_path
from agentforge.config.roles import RoleResolver
from agentforge.config.schema import ALL_ROLES, GuardrailsConfig
from agentforge.kernel.store import utc_now_iso
from agentforge.prompts.guidance import GUIDANCE

Value = str | list[str] | int | float | None
FIELDS = frozenset(GuardrailsConfig.model_fields) - {"hitl_mode"}
SHARED = "shared"


def fingerprint(data: object) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


class PublishedValue(BaseModel):
    revision: int = 0
    value: Value
    follow_shared: bool = False


class ConfigurationSnapshot(BaseModel):
    values: dict[str, PublishedValue]
    role_prompts: dict[str, str] = Field(default_factory=dict)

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
            and all(s.strip() and len(s) <= 2000 for s in value)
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
        self.path = path or (
            Path(configured).expanduser().resolve()
            if configured
            else default_global_config_path().with_name("run-reviews.db")
        )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS versions (
                    revision INTEGER PRIMARY KEY, scope TEXT NOT NULL, target TEXT NOT NULL,
                    value TEXT, created_at TEXT NOT NULL, review_id TEXT, suggestion_id TEXT
                );
                CREATE INDEX IF NOT EXISTS version_targets ON versions(scope, target, revision);
                CREATE TABLE IF NOT EXISTS reviews (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, state TEXT NOT NULL,
                    created_at TEXT NOT NULL, report TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS reviews_by_run ON reviews(run_id, created_at);
                CREATE TABLE IF NOT EXISTS actions (
                    review_id TEXT NOT NULL, suggestion_id TEXT NOT NULL, action TEXT NOT NULL,
                    result TEXT NOT NULL, PRIMARY KEY(review_id, suggestion_id, action)
                );
            """)
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        finally:
            conn.close()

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
            inheritance = isinstance(value, dict) and value.get("follow_shared") is True
            active[(row["scope"], row["target"])] = PublishedValue(
                revision=row["revision"],
                value=None if inheritance else value,
                follow_shared=inheritance,
            )
        return active

    @staticmethod
    def publish(
        conn: sqlite3.Connection,
        scope: str,
        target: str,
        value: Value,
        review_id: str,
        suggestion_id: str,
        *,
        inherit: bool = False,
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
                None
                if clear
                else json.dumps({"follow_shared": True} if inherit else value, ensure_ascii=False),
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
            with self.transaction() as tx:
                published = self.active(tx, project_id)
        else:
            published = {}
        if exclude is not None:
            published.pop(exclude, None)
        resolved = resolver.resolve_all(load_skills=False)
        defaults = {f"prompts.{key}": value for key, value in GUIDANCE.items()}
        defaults.update({f"roles.{key}.rules": list(role.rules) for key, role in resolved.items()})
        defaults.update(
            {f"steps.{key}": getattr(resolver.config.guardrails, key) for key in FIELDS}
        )
        overrides = local_targets(resolver)
        values = {}
        for key, value in defaults.items():
            local = published.get((project_id, key))
            shared = published.get((SHARED, key))
            if local and not local.follow_shared:
                values[key] = local
            elif shared and (local or key not in overrides):
                values[key] = shared
            else:
                values[key] = PublishedValue(value=value)
        return ConfigurationSnapshot(
            values=values, role_prompts={key: role.prompt_text for key, role in resolved.items()}
        )


def local_targets(resolver: RoleResolver) -> set[str]:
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
