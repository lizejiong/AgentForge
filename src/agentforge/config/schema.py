"""Pydantic schema for .agentforge/config.yaml, org-config.yaml, and project overrides."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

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

_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MCP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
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


class McpServerConfig(BaseModel):
    """Controlled MCP server declaration (secrets must come from env_passthrough, never plaintext)."""

    model_config = ConfigDict(extra="forbid")

    access: Literal["read_only", "write"]
    transport: Literal["stdio", "http"] = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None
    env_passthrough: list[str] = Field(default_factory=list)
    allowed_tools: list[str] = Field(default_factory=list)

    @field_validator("env_passthrough")
    @classmethod
    def _validate_env_names(cls, names: list[str]) -> list[str]:
        for name in names:
            if not _ENV_VAR_RE.match(name):
                raise ValueError(f"Invalid env_passthrough variable name: '{name}'")
        return names

    @model_validator(mode="after")
    def _validate_transport(self) -> McpServerConfig:
        if self.transport == "stdio" and not self.command:
            raise ValueError("MCP stdio transport requires 'command'")
        if self.transport == "http" and not self.url:
            raise ValueError("MCP http transport requires 'url'")
        return self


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
    mcps: list[str] = Field(default_factory=list)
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
    mcps: dict[str, McpServerConfig] = Field(default_factory=dict)

    @field_validator("mcps")
    @classmethod
    def _validate_mcp_names(cls, mapping: dict[str, McpServerConfig]) -> dict[str, McpServerConfig]:
        for name in mapping:
            if not _MCP_NAME_RE.match(name):
                raise ValueError(
                    f"Invalid MCP server name '{name}': must match ^[A-Za-z0-9][A-Za-z0-9_-]{{0,63}}$"
                )
        return mapping

    @model_validator(mode="after")
    def _validate_role_mcps(self) -> AgentConfig:
        for role_name, role_cfg in self.roles.items():
            for mcp_name in role_cfg.mcps:
                if mcp_name not in self.mcps:
                    raise ValueError(
                        f"Role '{role_name}' references undeclared MCP server '{mcp_name}'"
                    )
                if role_name in READONLY_ROLES and self.mcps[mcp_name].access != "read_only":
                    raise ValueError(
                        f"Read-only role '{role_name}' cannot mount write-capable MCP '{mcp_name}'"
                    )
        return self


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
    mcps: list[str] | None = None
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
    mcps: dict[str, McpServerConfig] | None = None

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
    max_td_verify_revisions: int = Field(default=2, ge=0)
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


class WorktreeBootstrapConfig(BaseModel):
    symlinks: list[str] = Field(default_factory=list)
    copies: list[str] = Field(default_factory=list)
    env_files: list[str] = Field(default_factory=list)
    commands: list[str] = Field(default_factory=list)


class ProjectCommandsConfig(BaseModel):
    profile: str | None = None
    build: str | None = None
    lint: str | None = None
    self_check: str | None = None
    test: str | None = None
    e2e: str | None = None
    test_report: TestReportConfig = Field(default_factory=TestReportConfig)
    protected_paths: list[str] = Field(default_factory=lambda: list(DEFAULT_PROTECTED_PATHS))
    test_file_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_TEST_FILE_PATTERNS))
    worktree_bootstrap: WorktreeBootstrapConfig = Field(default_factory=WorktreeBootstrapConfig)

    def effective_self_check(self) -> str | None:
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
