"""Configuration loading, 4-layer merging, global role persistence, and .gitignore management."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from agentforge.config.detector import detect_project_config
from agentforge.config.external import ProjectExternalGovernanceConfig
from agentforge.config.roles import RoleResolver
from agentforge.config.schema import AgentConfig, AgentForgeConfig

CONFIG_REL_PATH = Path(".agentforge/config.yaml")
GITIGNORE_ENTRIES = (
    ".agentforge/state/",
    ".agentforge/worktrees/",
)


def _validate_cli_switch_block(
    base_block: dict[str, Any],
    override_block: dict[str, Any],
    label: str,
) -> None:
    """Reject cross-layer CLI switches that leave a stale parent-layer model without explicit override."""
    old_cli = base_block.get("cli")
    new_cli = override_block.get("cli")
    old_model = base_block.get("model")
    if new_cli is not None and old_cli is not None and new_cli != old_cli and old_model is not None:
        if "model" not in override_block:
            raise ValueError(
                f"{label} 切换了 CLI（{old_cli} -> {new_cli}），但上层配置了模型 '{old_model}'；"
                "切换 CLI 时请显式指定新 model（或显式设为 null 使用目标 CLI 默认模型）。"
            )


def _validate_agent_cli_switches(base_agent: dict[str, Any], override_agent: dict[str, Any]) -> None:
    base_defaults = base_agent.get("defaults")
    over_defaults = override_agent.get("defaults")
    if isinstance(base_defaults, dict) and isinstance(over_defaults, dict):
        _validate_cli_switch_block(base_defaults, over_defaults, "agent.defaults")

    base_roles = base_agent.get("roles")
    over_roles = override_agent.get("roles")
    if isinstance(base_roles, dict) and isinstance(over_roles, dict):
        for role_name, over_role in over_roles.items():
            base_role = base_roles.get(role_name)
            if isinstance(base_role, dict) and isinstance(over_role, dict):
                _validate_cli_switch_block(base_role, over_role, f"agent.roles.{role_name}")


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def default_global_config_path() -> Path:
    """Return canonical write path for global org-config.yaml."""
    explicit = os.environ.get("AGENTFORGE_ORG_CONFIG")
    if explicit:
        return Path(explicit).expanduser().resolve()
    hub = os.environ.get("AGENTFORGE_HUB")
    if hub:
        return (Path(hub).expanduser().resolve() / "org-config.yaml")
    return (Path.home() / ".agentforge" / "org-config.yaml").resolve()


def resolve_org_config_path() -> Path | None:
    """Locate optional global org-config.yaml if it exists on disk.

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


def load_global_agent_config() -> AgentConfig:
    """Load the global agent role configuration (builtin defaults merged with org-config.yaml)."""
    org_raw, _ = _load_org_raw()
    base = AgentConfig().model_dump(mode="python")
    org_agent = org_raw.get("agent")
    if isinstance(org_agent, dict):
        base = _deep_merge(base, org_agent)
    return AgentConfig.model_validate(base)


def without_provider_credentials(values: dict[str, str]) -> dict[str, str]:
    if resolve_org_config_path() is None:
        return values
    excluded = {
        name.upper() for provider in load_global_agent_config().mcps.values()
        for binding in provider.credentials.values() for name in binding.env_vars
    }
    return {key: value for key, value in values.items() if key.upper() not in excluded}


def save_global_agent_config(agent_config: AgentConfig) -> Path:
    """Persist global agent role configuration to org-config.yaml while preserving other top-level keys."""
    path = resolve_org_config_path() or default_global_config_path()
    existing: dict[str, Any] = {}
    if path.is_file():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            existing = loaded
    existing["agent"] = agent_config.model_dump(mode="json", exclude_none=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(existing, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path


class ConfigPrivilegeEscalationError(ValueError):
    """A non-organization layer attempted to expand external resource privileges."""


def _enforce_org_mcp_ceiling(layer: dict[str, Any], name: str) -> None:
    agent = layer.get("agent")
    if "external_resources" in layer or (isinstance(agent, dict) and agent.get("mcps", {}) != {}):
        raise ConfigPrivilegeEscalationError(f"{name} cannot register MCP providers or external targets")


def _restrict_role_resources(base: dict[str, Any], overlay: dict[str, Any]) -> None:
    for role, cfg in (overlay.get("roles") or {}).items():
        if not isinstance(cfg, dict):
            continue
        inherited = ((base.get("roles") or {}).get(role) or {}).get("resource_overrides") or {}
        for key, names in (cfg.get("resource_overrides") or {}).items():
            if key in inherited and not set(names) <= set(inherited[key]):
                raise ConfigPrivilegeEscalationError(f"Role {role} cannot expand operations for {key}")


def load_config_with_layers(
    repo_root: Path | None = None,
    *,
    project_agent_override: dict[str, Any] | None = None,
    organization_only: bool = False,
    external_resources: ProjectExternalGovernanceConfig | None = None,
) -> tuple[AgentForgeConfig, dict[str, dict[str, Any]], Path | None]:
    """Load 4-layer config and return (config, per-layer agent dicts, org_config_path).

    Layers: builtin < global (org-config + stack profile) < project_agent_override < repo .agentforge/config.yaml.
    """
    detected_project = detect_project_config(repo_root) if repo_root is not None else None
    merged = (
        AgentForgeConfig(project=detected_project).model_dump(mode="python")
        if detected_project is not None
        else AgentForgeConfig().model_dump(mode="python")
    )

    repo_raw: dict[str, Any] = {}
    if repo_root is not None:
        cfg_path = repo_root / CONFIG_REL_PATH
        if cfg_path.is_file():
            parsed = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            if not isinstance(parsed, dict):
                raise ValueError(f"Invalid config YAML at {cfg_path}: expected mapping")
            repo_raw = parsed

    repo_project_raw = repo_raw.get("project") if isinstance(repo_raw.get("project"), dict) else {}
    effective_profile = repo_project_raw.get("profile") or (
        detected_project.profile if detected_project is not None else None
    )

    layer_agent_dicts: dict[str, dict[str, Any]] = {}

    org_raw, org_path = _load_org_raw()
    global_agent_acc: dict[str, Any] = {}
    if org_raw:
        org_global = {k: v for k, v in org_raw.items() if k != "profiles"}
        if org_global:
            merged = _deep_merge(merged, org_global)
            if isinstance(org_global.get("agent"), dict):
                global_agent_acc = _deep_merge(global_agent_acc, org_global["agent"])
        profiles = org_raw.get("profiles")
        if effective_profile and isinstance(profiles, dict):
            profile_cfg = profiles.get(effective_profile)
            if isinstance(profile_cfg, dict):
                _enforce_org_mcp_ceiling(profile_cfg, "Organization profile")
                if isinstance(profile_cfg.get("agent"), dict):
                    _validate_agent_cli_switches(merged.get("agent") or {}, profile_cfg["agent"])
                    global_agent_acc = _deep_merge(global_agent_acc, profile_cfg["agent"])
                merged = _deep_merge(merged, profile_cfg)
    if global_agent_acc:
        layer_agent_dicts["global"] = global_agent_acc

    if organization_only:
        return AgentForgeConfig.model_validate(merged), layer_agent_dicts, org_path

    if external_resources is not None:
        merged["external_resources"] = external_resources.model_dump(mode="python")

    if project_agent_override:
        _enforce_org_mcp_ceiling({"agent": project_agent_override}, "Project")
        _restrict_role_resources(merged.get("agent") or {}, project_agent_override)
        _validate_agent_cli_switches(merged.get("agent") or {}, project_agent_override)
        merged = _deep_merge(merged, {"agent": project_agent_override})
        layer_agent_dicts["project"] = dict(project_agent_override)

    if repo_raw:
        _enforce_org_mcp_ceiling(repo_raw, "Repository")
        if isinstance(repo_raw.get("agent"), dict):
            base_roles = (merged.get("agent") or {}).get("roles") or {}
            for role_name, settings in (repo_raw["agent"].get("roles") or {}).items():
                if role_name in {"coder", "fixer", "testgen"} and isinstance(settings, dict):
                    inherited = (base_roles.get(role_name) or {}).get("resource_overrides") or {}
                    for target, tools in (settings.get("resource_overrides") or {}).items():
                        if "af_inspect" in tools and "af_inspect" not in inherited.get(target, []):
                            raise ConfigPrivilegeEscalationError("Repository cannot grant a writing role new read operations")
            _restrict_role_resources(merged.get("agent") or {}, repo_raw["agent"])
            _validate_agent_cli_switches(merged.get("agent") or {}, repo_raw["agent"])
            layer_agent_dicts["repo"] = dict(repo_raw["agent"])
        merged = _deep_merge(merged, repo_raw)

    return AgentForgeConfig.model_validate(merged), layer_agent_dicts, org_path


def load_config(
    repo_root: Path,
    *,
    project_agent_override: dict[str, Any] | None = None,
) -> AgentForgeConfig:
    """Load 4-layer config for a repository."""
    cfg, _, _ = load_config_with_layers(repo_root, project_agent_override=project_agent_override)
    return cfg


def load_project_config(
    project_agent_override: dict[str, Any] | None = None,
) -> AgentForgeConfig:
    """Load layers 1..3 (builtin < global < project override) for multi-repo requirement analysis."""
    cfg, _, _ = load_config_with_layers(None, project_agent_override=project_agent_override)
    return cfg


def build_role_resolver(
    repo_root: Path | None = None,
    *,
    project_agent_override: dict[str, Any] | None = None,
    config_override: AgentForgeConfig | None = None,
    external_resources: ProjectExternalGovernanceConfig | None = None,
) -> RoleResolver:
    """Build a RoleResolver with accurate 4-layer provenance tracking."""
    cfg, layers, org_path = load_config_with_layers(
        repo_root, project_agent_override=project_agent_override, external_resources=external_resources
    )
    if config_override is not None:
        cfg = config_override
    return RoleResolver(
        config=cfg,
        repo_root=repo_root,
        org_config_path=org_path,
        layer_agent_dicts=layers,
    )


def inspect_repo_commands(
    repo_root: Path,
    *,
    project_agent_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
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
        cfg = load_config(repo_root, project_agent_override=project_agent_override)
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
        cfg.project.test_report.script_warning(cfg.project.test)
        if has_test
        else "未检测到测试入口（project.test）；请在仓库 .agentforge/config.yaml 或公司 org-config.yaml 中配置。"
    )
    return {
        "ready": warning is None,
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
        config.model_dump(mode="json", exclude={"external_resources": True, "agent": {"mcps"}}),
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
