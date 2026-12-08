"""Pydantic schema for .agentforge/config.yaml."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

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


class AgentConfig(BaseModel):
    default_agent: Literal["claude-code", "codex"] = "claude-code"
    review_agent: Literal["claude-code", "codex"] | None = None

    def effective_review_agent(self) -> Literal["claude-code", "codex"]:
        return self.review_agent or self.default_agent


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


class AgentForgeConfig(BaseModel):
    schema_version: Literal["0.1"] = "0.1"
    agent: AgentConfig = Field(default_factory=AgentConfig)
    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig)
    project: ProjectCommandsConfig = Field(default_factory=ProjectCommandsConfig)
