"""Base abstractions for external Coding Agent adapters (TD §3.1 - §3.2, TD-AF-002)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field

from agentforge.config.roles import ResolvedMcp
from agentforge.contracts.external import ExternalReference
from agentforge.mcp_runtime.bridge import ProxyEndpoint


class ReadOnlyCapabilityError(RuntimeError):
    """Raised when a read-only step cannot enforce read-only permissions or receives write MCPs."""


class AdapterCapabilityError(RuntimeError):
    """Raised when a requested model or MCP scoping capability is unsupported by the target CLI."""


class ExitReason(str, Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELED = "canceled"


class CapabilityMatrix(BaseModel):
    cli_name: str
    cli_version: str
    installed: bool
    authenticated: bool
    auth_detail: str
    read_only_enforced: bool
    sandbox_error: str | None = None
    structured_output: bool
    session_resume: bool
    stream_progress: bool
    cost_telemetry: bool
    model_selection: bool = False
    reasoning_effort: bool = False
    mcp_scoping: bool = False

    @classmethod
    def unavailable(cls, cli_name: str, error: FileNotFoundError | ValueError) -> "CapabilityMatrix":
        return cls(
            cli_name=cli_name,
            cli_version="not-installed" if isinstance(error, FileNotFoundError) else "unsupported-entrypoint",
            installed=False,
            authenticated=False,
            auth_detail=str(error),
            read_only_enforced=False,
            structured_output=False,
            session_resume=False,
            stream_progress=False,
            cost_telemetry=False,
        )


class UsageTelemetry(BaseModel):
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None


class InvocationRecord(BaseModel):
    invocation_id: str
    run_id: str
    cycle: int
    step_key: str
    task_id: str | None = None
    role_name: str = "coder"
    prompt_id: str | None = None
    attempt: int = 1
    trigger_reason: str = "initial"
    cli_name: str
    cli_version: str
    model: str | None = None
    reasoning_effort: str | None = None
    skills_used: list[str] = Field(default_factory=list)
    mcps_used: list[str] = Field(default_factory=list)
    mode: Literal["read_only", "workspace_write"]
    workspace_commit_sha: str
    session_id: str | None = None
    session_resumed: bool = False
    exit_reason: ExitReason
    exit_code: int | None = None
    artifact_paths: list[str] = Field(default_factory=list)
    duration_ms: int
    usage: UsageTelemetry | None = None
    raw_log_path: str
    error_summary: str | None = None


@dataclass
class TaskDelegation:
    run_id: str
    cycle: int
    step_key: str
    mode: Literal["read_only", "workspace_write"]
    objective: str
    prompt: str
    workspace_path: Path
    workspace_commit_sha: str
    output_dir: Path
    task_id: str | None = None
    role_name: str = "coder"
    prompt_id: str | None = None
    attempt: int = 1
    trigger_reason: str = "initial"
    model: str | None = None
    reasoning_effort: str | None = None
    skills_used: list[str] = field(default_factory=list)
    allowed_mcps: list[ResolvedMcp] = field(default_factory=list)
    mcp_endpoints: list[ProxyEndpoint] = field(default_factory=list)
    agent_env_allowlist: list[str] = field(default_factory=list)
    mcp_governed: bool = False
    context_files: list[str] = field(default_factory=list)
    read_only_dirs: list[Path] = field(default_factory=list)
    image_paths: list[Path] = field(default_factory=list)
    session_id_to_resume: str | None = None
    output_schema: dict[str, Any] | None = None
    timeout_sec: int = 900
    max_budget_usd: float | None = None


@dataclass
class AdapterPlan:
    program: str
    args: list[str]
    stdin_text: str
    env_extra: dict[str, str] = field(default_factory=dict)
    output_file: Path | None = None
    schema_file: Path | None = None
    session_resumed: bool = False
    downgraded_new_session: bool = False
    cleanup_callbacks: list[Callable[[], None]] = field(default_factory=list)


@dataclass
class ParsedEvent:
    event_type: str
    session_id: str | None = None
    progress_text: str | None = None
    structured_output: dict[str, Any] | None = None
    text_output: str | None = None
    usage: UsageTelemetry | None = None
    is_final: bool = False
    error_text: str | None = None


@dataclass
class InvocationResult:
    record: InvocationRecord
    structured_output: dict[str, Any] | None = None
    text_output: str = ""
    cleanup_confirmed: bool = True
    external_references: list[ExternalReference] = field(default_factory=list)
    remaining_dir_pids: list[int] = field(default_factory=list)


class AgentAdapter(ABC):
    """Unified interface implemented by each external Coding Agent CLI adapter."""

    cli_name: str

    @abstractmethod
    async def detect_capabilities(self) -> CapabilityMatrix:
        """Detect CLI installation, version, auth status, and supported capabilities."""

    @abstractmethod
    def build_plan(self, delegation: TaskDelegation, work_tmp_dir: Path) -> AdapterPlan:
        """Build argv array (no shell) and stdin payload for the invocation."""

    @abstractmethod
    def parse_line(self, line: str) -> ParsedEvent | None:
        """Parse a single machine-readable stdout JSON line. Must ignore unknown event types safely."""

    def finalize_output(
        self,
        plan: AdapterPlan,
        events: list[ParsedEvent],
    ) -> tuple[dict[str, Any] | None, str, UsageTelemetry | None]:
        """Extract final structured_output, text_output, and aggregated UsageTelemetry."""
        structured: dict[str, Any] | None = None
        text_parts: list[str] = []
        usage: UsageTelemetry | None = None

        for ev in events:
            if ev.structured_output is not None:
                structured = ev.structured_output
            if ev.text_output:
                text_parts.append(ev.text_output)
            if ev.usage is not None:
                usage = ev.usage

        text = text_parts[-1] if text_parts else ""
        return structured, text, usage

    def cleanup_plan(self, plan: AdapterPlan) -> None:
        """Run any plan-scoped cleanup callbacks (e.g., removing temporary hooks)."""
        for cb in reversed(plan.cleanup_callbacks):
            try:
                cb()
            except Exception:
                pass
