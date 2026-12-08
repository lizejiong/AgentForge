"""Configuration loading, saving, and .gitignore management."""

from __future__ import annotations

import os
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


def resolve_org_config_path() -> Path | None:
    """Locate optional company-wide org-config.yaml.

    Search order:
    1. AGENTFORGE_ORG_CONFIG environment variable
    2. $AGENTFORGE_HUB/org-config.yaml (when AGENTFORGE_HUB is set)
    3. ~/.agentforge/org-config.yaml
    """
    explicit = os.environ.get("AGENTFORGE_ORG_CONFIG")
    if explicit:
        path = Path(explicit).expanduser().resolve()
        return path if path.is_file() else None
    hub = os.environ.get("AGENTFORGE_HUB")
    if hub:
        candidate = Path(hub).expanduser().resolve() / "org-config.yaml"
        if candidate.is_file():
            return candidate
    default_path = (Path.home() / ".agentforge" / "org-config.yaml").resolve()
    return default_path if default_path.is_file() else None


def _load_org_raw() -> tuple[dict[str, Any], Path | None]:
    path = resolve_org_config_path()
    if path is None:
        return {}, None
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid org config YAML at {path}: expected mapping")
    return raw, path


def load_config(repo_root: Path) -> AgentForgeConfig:
    """Load layered config: auto-detected < org defaults & stack profile < repo .agentforge/config.yaml."""
    detected_project = detect_project_config(repo_root)
    merged = AgentForgeConfig(project=detected_project).model_dump(mode="python")

    repo_raw: dict[str, Any] = {}
    cfg_path = repo_root / CONFIG_REL_PATH
    if cfg_path.is_file():
        parsed = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        if not isinstance(parsed, dict):
            raise ValueError(f"Invalid config YAML at {cfg_path}: expected mapping")
        repo_raw = parsed

    # Determine effective stack profile (explicit repo project.profile wins over auto-detected profile)
    repo_project_raw = repo_raw.get("project") if isinstance(repo_raw.get("project"), dict) else {}
    effective_profile = repo_project_raw.get("profile") or detected_project.profile

    org_raw, _ = _load_org_raw()
    if org_raw:
        org_global = {k: v for k, v in org_raw.items() if k != "profiles"}
        if org_global:
            merged = _deep_merge(merged, org_global)
        profiles = org_raw.get("profiles")
        if effective_profile and isinstance(profiles, dict):
            profile_cfg = profiles.get(effective_profile)
            if isinstance(profile_cfg, dict):
                merged = _deep_merge(merged, profile_cfg)

    if repo_raw:
        merged = _deep_merge(merged, repo_raw)

    return AgentForgeConfig.model_validate(merged)


def inspect_repo_commands(repo_root: Path) -> dict[str, Any]:
    """Return resolved build/lint/self_check/test commands and pre-flight readiness for a repository."""
    if not repo_root.is_dir():
        return {
            "ready": False,
            "profile": None,
            "org_profile_applied": False,
            "has_repo_config": False,
            "build": None,
            "lint": None,
            "self_check": None,
            "test": None,
            "warning": f"仓库目录不可用：{repo_root}",
        }
    try:
        cfg = load_config(repo_root)
    except Exception as exc:
        return {
            "ready": False,
            "profile": None,
            "org_profile_applied": False,
            "has_repo_config": (repo_root / CONFIG_REL_PATH).is_file(),
            "build": None,
            "lint": None,
            "self_check": None,
            "test": None,
            "warning": f"配置读取失败：{exc}",
        }

    org_raw, _ = _load_org_raw()
    profiles = org_raw.get("profiles") if isinstance(org_raw.get("profiles"), dict) else {}
    org_applied = bool(org_raw) and (
        bool({k for k in org_raw if k != "profiles"})
        or (bool(cfg.project.profile) and cfg.project.profile in profiles)
    )
    has_test = bool(cfg.project.test)
    warning = (
        None
        if has_test
        else f"未检测到测试入口（project.test）；请在仓库 .agentforge/config.yaml 或公司 org-config.yaml 中配置。"
    )
    return {
        "ready": has_test,
        "profile": cfg.project.profile,
        "org_profile_applied": org_applied,
        "has_repo_config": (repo_root / CONFIG_REL_PATH).is_file(),
        "build": cfg.project.build,
        "lint": cfg.project.lint,
        "self_check": cfg.project.effective_self_check(),
        "test": cfg.project.test,
        "warning": warning,
    }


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
