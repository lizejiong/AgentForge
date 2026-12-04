"""Configuration loading, saving, and .gitignore management."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from agentforge.config.detector import detect_project_config
from agentforge.config.schema import AgentForgeConfig

CONFIG_REL_PATH = Path(".agentforge/config.yaml")
GITIGNORE_ENTRIES = (
    ".agentforge/state/",
    ".agentforge/worktrees/",
)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def load_config(repo_root: Path) -> AgentForgeConfig:
    """Load .agentforge/config.yaml merged on top of auto-detected project defaults."""
    detected_project = detect_project_config(repo_root)
    base_cfg = AgentForgeConfig(project=detected_project)

    cfg_path = repo_root / CONFIG_REL_PATH
    if not cfg_path.is_file():
        return base_cfg

    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid config YAML at {cfg_path}: expected mapping")

    merged = _deep_merge(base_cfg.model_dump(mode="python"), raw)
    return AgentForgeConfig.model_validate(merged)


def save_config(repo_root: Path, config: AgentForgeConfig) -> Path:
    """Write .agentforge/config.yaml to disk."""
    cfg_path = repo_root / CONFIG_REL_PATH
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    content = yaml.safe_dump(
        config.model_dump(mode="json", exclude_none=False),
        sort_keys=False,
        allow_unicode=True,
    )
    cfg_path.write_text(content, encoding="utf-8")
    return cfg_path


def ensure_gitignore(repo_root: Path) -> bool:
    """Ensure .agentforge/state/ and .agentforge/worktrees/ are present in .gitignore.

    Returns True if .gitignore was modified.
    """
    gitignore_path = repo_root / ".gitignore"
    existing = gitignore_path.read_text(encoding="utf-8") if gitignore_path.is_file() else ""
    lines = [line.strip() for line in existing.splitlines()]

    missing = [entry for entry in GITIGNORE_ENTRIES if entry not in lines]
    if not missing:
        return False

    prefix = existing
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    addition = "\n# AgentForge runtime state & worktrees\n" + "\n".join(missing) + "\n"
    gitignore_path.write_text(prefix + addition, encoding="utf-8")
    return True
