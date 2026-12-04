"""Configuration subsystem for AgentForge."""

from agentforge.config.detector import detect_project_config
from agentforge.config.loader import ensure_gitignore, load_config, save_config
from agentforge.config.schema import (
    AgentConfig,
    AgentForgeConfig,
    GuardrailsConfig,
    ProjectCommandsConfig,
    TestReportConfig,
    WorktreeBootstrapConfig,
)

__all__ = [
    "AgentConfig",
    "AgentForgeConfig",
    "GuardrailsConfig",
    "ProjectCommandsConfig",
    "TestReportConfig",
    "WorktreeBootstrapConfig",
    "detect_project_config",
    "ensure_gitignore",
    "load_config",
    "save_config",
]
