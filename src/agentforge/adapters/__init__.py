"""External Coding Agent adapters and common InvocationRunner."""

from agentforge.adapters.agy import AgyAdapter
from agentforge.adapters.base import (
    AdapterCapabilityError,
    AdapterPlan,
    AgentAdapter,
    CapabilityMatrix,
    ExitReason,
    InvocationRecord,
    InvocationResult,
    ParsedEvent,
    ReadOnlyCapabilityError,
    TaskDelegation,
    UsageTelemetry,
)
from agentforge.adapters.claude_code import ClaudeCodeAdapter
from agentforge.adapters.codex import CodexAdapter
from agentforge.adapters.runner import InvocationRunner, get_adapter

__all__ = [
    "AdapterCapabilityError",
    "AdapterPlan",
    "AgentAdapter",
    "AgyAdapter",
    "CapabilityMatrix",
    "ClaudeCodeAdapter",
    "CodexAdapter",
    "ExitReason",
    "InvocationRecord",
    "InvocationResult",
    "InvocationRunner",
    "ParsedEvent",
    "ReadOnlyCapabilityError",
    "TaskDelegation",
    "UsageTelemetry",
    "get_adapter",
]
