"""Pydantic schema for .agentforge/config.yaml, org-config.yaml, and project overrides."""

from __future__ import annotations

import re
from pathlib import PureWindowsPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agentforge.config.argv import Argv
from agentforge.config.external import (
    Identifier,
    McpProviderConfig,
    ProjectExternalGovernanceConfig,
)

DEFAULT_TEST_FILE_PATTERNS: list[str] = [
    "*_test.go",
    "*.test.*",
    "*.spec.*",
    "test_*.py",
    "*_test.py",
    "tests/**",
    "test/**",
    "__tests__/**",
    "e2e/**",
]

DEFAULT_PROTECTED_PATHS: list[str] = [
    ".github/workflows/**",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "uv.lock",
    "poetry.lock",
    "go.sum",
    "Cargo.lock",
]

AgentName = Literal["claude-code", "codex", "agy"]
RoleName = Literal[
    "analyst",
    "planner",
    "coder",
    "fixer",
    "testgen",
    "reviewer",
    "auditor",
]
ALL_ROLES: tuple[RoleName, ...] = (
    "analyst",
    "planner",
    "coder",
    "fixer",
    "testgen",
    "reviewer",
    "auditor",
)
READONLY_ROLES: frozenset[str] = frozenset({"analyst", "planner", "reviewer", "auditor"})
ReasoningEffort = Literal["low", "medium", "high", "xhigh"]

_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_skill_name(name: str) -> str:
    if not _SKILL_NAME_RE.match(name) or ".." in name:
        raise ValueError(
            f"Invalid skill name '{name}': must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$ without '..'"
        )
    return name


class SkillSettingsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paths: list[str] = Field(default_factory=list)
    max_chars_per_skill: int = Field(default=16_000, ge=500, le=100_000)
    max_total_chars: int = Field(default=48_000, ge=1_000, le=200_000)


class AgentDefaultsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cli: AgentName = "claude-code"
    model: str | None = None
    reasoning_effort: ReasoningEffort | None = None
    skills: list[str] = Field(default_factory=list)

    @field_validator("skills")
    @classmethod
    def _validate_skills(cls, items: list[str]) -> list[str]:
        return [validate_skill_name(item) for item in items]


class RoleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cli: AgentName | None = None
    model: str | None = None
    reasoning_effort: ReasoningEffort | None = None
    prompt: str | None = None
    prompt_file: str | None = None
    rules: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    inherit_skills: bool = True
    resource_overrides: dict[Identifier, list[Identifier]] = Field(default_factory=dict)
    timeout_sec: int | None = Field(default=None, ge=10)
    max_budget_usd: float | None = Field(default=None, gt=0)

    @field_validator("skills")
    @classmethod
    def _validate_skills(cls, items: list[str]) -> list[str]:
        return [validate_skill_name(item) for item in items]

    @field_validator("rules")
    @classmethod
    def _normalize_rules(cls, items: list[str]) -> list[str]:
        return [r.strip() for r in items if r and r.strip()]


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    defaults: AgentDefaultsConfig = Field(default_factory=AgentDefaultsConfig)
    roles: dict[RoleName, RoleConfig] = Field(default_factory=dict)
    skills: SkillSettingsConfig = Field(default_factory=SkillSettingsConfig)
    mcps: dict[Identifier, McpProviderConfig] = Field(default_factory=dict)


class AgentDefaultsOverrideConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cli: AgentName | None = None
    model: str | None = None
    reasoning_effort: ReasoningEffort | None = None
    skills: list[str] | None = None

    @field_validator("skills")
    @classmethod
    def _validate_skills(cls, items: list[str] | None) -> list[str] | None:
        if items is None:
            return None
        return [validate_skill_name(item) for item in items]


class RoleOverrideConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cli: AgentName | None = None
    model: str | None = None
    reasoning_effort: ReasoningEffort | None = None
    prompt: str | None = None
    prompt_file: str | None = None
    rules: list[str] | None = None
    skills: list[str] | None = None
    inherit_skills: bool | None = None
    resource_overrides: dict[Identifier, list[Identifier]] | None = None
    timeout_sec: int | None = Field(default=None, ge=10)
    max_budget_usd: float | None = Field(default=None, gt=0)

    @field_validator("skills")
    @classmethod
    def _validate_skills(cls, items: list[str] | None) -> list[str] | None:
        if items is None:
            return None
        return [validate_skill_name(item) for item in items]

    @field_validator("rules")
    @classmethod
    def _normalize_rules(cls, items: list[str] | None) -> list[str] | None:
        if items is None:
            return None
        return [r.strip() for r in items if r and r.strip()]


class SkillSettingsOverrideConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paths: list[str] | None = None
    max_chars_per_skill: int | None = Field(default=None, ge=500, le=100_000)
    max_total_chars: int | None = Field(default=None, ge=1_000, le=200_000)


class AgentOverrideConfig(BaseModel):
    """Partial agent configuration overlay used at BusinessProject level."""

    model_config = ConfigDict(extra="forbid")

    defaults: AgentDefaultsOverrideConfig | None = None
    roles: dict[RoleName, RoleOverrideConfig] | None = None
    skills: SkillSettingsOverrideConfig | None = None

    def to_merge_dict(self) -> dict[str, Any]:
        """Serialize only explicitly configured fields so unset keys never clobber parent layers."""
        return self.model_dump(mode="python", exclude_unset=True)


class GuardrailsConfig(BaseModel):
    hitl_mode: Literal["standard", "auto"] = "standard"
    max_parallel_worktrees: int = Field(default=3, ge=1, le=8)
    step_timeout_sec: int = Field(default=900, ge=10)
    command_timeout_sec: int = Field(default=600, ge=5)
    max_budget_usd: float | None = Field(default=None, gt=0)
    # Default retry & rollback caps from PRD §5.3
    max_task_self_heal: int = Field(default=2, ge=0)
    max_plan_gate_retries: int = Field(default=2, ge=0)
    max_schema_self_heal: int = Field(default=2, ge=0)
    max_merge_conflict_retries: int = Field(default=1, ge=0)
    max_cr_fix_rounds: int = Field(default=2, ge=0)
    max_triage_rounds: int = Field(default=2, ge=0)
    max_cross_stage_rollbacks: int = Field(default=3, ge=0)
    max_same_error_repeats: int = Field(default=2, ge=2)


class TestReportConfig(BaseModel):
    format: Literal["auto", "junit", "jest_json", "go_json", "raw_output"] = "auto"
    output_path: str | None = None

    def script_warning(self, test: list[str] | None) -> str | None:
        if self.format != "auto" or not test:
            return None
        launcher = PureWindowsPath(test[0]).stem.lower()
        if launcher in {"npm", "pnpm", "yarn"} and test[1:2] in (["test"], ["run"]):
            return "无法自动收集项目测试脚本的报告。请在「构建环境」选择 Vitest、Jest，或填写脚本输出的报告格式和路径。"
        return None


class WorktreeBootstrapConfig(BaseModel):
    symlinks: list[str] = Field(default_factory=list)
    copies: list[str] = Field(default_factory=list)
    env_files: list[str] = Field(default_factory=list)
    commands: list[Argv] = Field(default_factory=list)


class ProjectCommandsConfig(BaseModel):
    profile: str | None = None
    build: Argv | None = None
    lint: Argv | None = None
    self_check: Argv | None = None
    offline_test: Argv | None = None
    external_resource_ids: list[Identifier] | None = None
    test: Argv | None = None
    e2e: Argv | None = None
    test_report: TestReportConfig = Field(default_factory=TestReportConfig)
    protected_paths: list[str] = Field(default_factory=lambda: list(DEFAULT_PROTECTED_PATHS))
    test_file_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_TEST_FILE_PATTERNS))
    worktree_bootstrap: WorktreeBootstrapConfig = Field(default_factory=WorktreeBootstrapConfig)

    def effective_self_check(self) -> list[str] | None:
        return self.self_check or self.test


class ReviewConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auto: Literal["off", "on_failure", "always"] = "off"


class AgentForgeConfig(BaseModel):
    schema_version: Literal["0.1"] = "0.1"
    agent: AgentConfig = Field(default_factory=AgentConfig)
    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig)
    project: ProjectCommandsConfig = Field(default_factory=ProjectCommandsConfig)
    review: ReviewConfig = Field(default_factory=ReviewConfig)
    external_resources: ProjectExternalGovernanceConfig = Field(default_factory=ProjectExternalGovernanceConfig)

    @model_validator(mode="after")
    def _validate_resource_policy(self) -> AgentForgeConfig:
        self.external_resources.validate_bindings(self.agent.mcps)
        for role, settings in self.agent.roles.items():
            for resource_id, names in settings.resource_overrides.items():
                from agentforge.config.external import AGENT_TOOLS, TOOL_KINDS

                if any(name not in AGENT_TOOLS for name in names):
                    raise ValueError(f"Role {role} requests a kernel-only or unknown operation")
                if role in READONLY_ROLES and any(TOOL_KINDS[name] != "read" for name in names):
                    raise ValueError(f"Read-only role {role} requests a non-read operation")
                resource = self.external_resources.resources.get(resource_id)
                if resource and not set(names) <= resource.tools(self.agent.mcps[resource.provider_id]):
                    raise ValueError(f"Role {role} exceeds the operation ceiling for {resource_id}")
        return self
