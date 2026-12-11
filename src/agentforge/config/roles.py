"""RoleResolver: resolves the 7 standard roles with 4-layer provenance and safety checks."""

from __future__ import annotations

import hashlib
import os
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from agentforge.config.schema import (
    ALL_ROLES,
    READONLY_ROLES,
    AgentForgeConfig,
    AgentName,
    McpServerConfig,
    ReasoningEffort,
    RoleConfig,
    RoleName,
)
from agentforge.config.skills import ResolvedSkill, SkillLoader

ConfigLayerSource = Literal["builtin", "global", "project", "repo"]
_LAYER_ORDER: tuple[ConfigLayerSource, ...] = ("builtin", "global", "project", "repo")


class RoleResolutionError(ValueError):
    """Raised when a role's prompt file, skills, or MCP bindings cannot be safely resolved."""


@dataclass(frozen=True)
class ResolvedMcp:
    name: str
    config: McpServerConfig

    def to_snapshot_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "access": self.config.access,
            "transport": self.config.transport,
            "allowed_tools": list(self.config.allowed_tools),
        }


@dataclass(frozen=True)
class ResolvedRole:
    role_name: RoleName
    cli: AgentName
    model: str | None = None
    reasoning_effort: ReasoningEffort | None = None
    prompt_text: str = ""
    rules: tuple[str, ...] = ()
    skills: tuple[ResolvedSkill, ...] = ()
    mcps: tuple[ResolvedMcp, ...] = ()
    timeout_sec: int = 900
    max_budget_usd: float | None = None
    source: ConfigLayerSource = "builtin"
    field_sources: dict[str, str] = field(default_factory=dict)

    @property
    def session_fingerprint(self) -> str:
        mcp_sig = ",".join(sorted(m.name for m in self.mcps))
        return f"{self.cli}|{self.model or ''}|{self.reasoning_effort or ''}|{mcp_sig}"

    @property
    def read_only_skill_dirs(self) -> list[Path]:
        dirs: list[Path] = []
        for sk in self.skills:
            if sk.references_dir is not None and sk.references_dir not in dirs:
                dirs.append(sk.references_dir)
        return dirs

    def to_snapshot_dict(self) -> dict[str, Any]:
        prompt_hash = (
            hashlib.sha256(self.prompt_text.encode("utf-8")).hexdigest()
            if self.prompt_text
            else None
        )
        return {
            "role_name": self.role_name,
            "cli": self.cli,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "rules": list(self.rules),
            "prompt_sha256": prompt_hash,
            "skills": [s.to_snapshot_dict() for s in self.skills],
            "mcps": [m.to_snapshot_dict() for m in self.mcps],
            "timeout_sec": self.timeout_sec,
            "max_budget_usd": self.max_budget_usd,
            "source": self.source,
            "field_sources": dict(self.field_sources),
            "session_fingerprint": self.session_fingerprint,
        }


def _dedup_preserve(items: list[str]) -> list[str]:
    out: list[str] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


class RoleResolver:
    """Resolves RoleName -> ResolvedRole using 2-level role/defaults rules and 4-layer provenance."""

    def __init__(
        self,
        config: AgentForgeConfig,
        repo_root: Path | None = None,
        org_config_path: Path | None = None,
        layer_agent_dicts: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.config = config
        self.repo_root = repo_root.resolve() if repo_root else None
        self.org_config_path = org_config_path.resolve() if org_config_path else None
        self.layer_agent_dicts = layer_agent_dicts or {}
        self._frozen_prompts: dict[str, str] = {}
        self.skill_loader = SkillLoader(
            settings=config.agent.skills,
            repo_root=self.repo_root,
            org_config_path=self.org_config_path,
        )

    def with_frozen_config(
        self, config: AgentForgeConfig, prompts: dict[str, str]
    ) -> RoleResolver:
        resolver = copy(self)
        resolver.config = config
        resolver._frozen_prompts = prompts
        return resolver

    def _allowed_prompt_roots(self) -> list[Path]:
        roots: list[Path] = []
        if self.repo_root is not None:
            roots.append(self.repo_root)
        if self.org_config_path is not None:
            roots.append(self.org_config_path.parent)
        hub = os.environ.get("AGENTFORGE_HUB")
        if hub:
            roots.append(Path(hub).expanduser().resolve())
        roots.append((Path.home() / ".agentforge").resolve())
        return roots

    def _load_prompt_file(self, raw_path: str) -> str:
        p = Path(raw_path).expanduser()
        if not p.is_absolute():
            if self.repo_root is not None:
                p = self.repo_root / p
            elif self.org_config_path is not None:
                p = self.org_config_path.parent / p
            else:
                p = Path.home() / ".agentforge" / p
        resolved = p.resolve()
        allowed_roots = self._allowed_prompt_roots()
        if not any(resolved == r or resolved.is_relative_to(r) for r in allowed_roots):
            raise RoleResolutionError(
                f"Role prompt_file '{raw_path}' must reside inside repository, org config dir, or ~/.agentforge"
            )
        if not resolved.is_file():
            raise RoleResolutionError(f"Role prompt_file not found: '{raw_path}'")
        try:
            return resolved.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise RoleResolutionError(f"Failed to read role prompt_file '{raw_path}': {exc}") from exc

    def _highest_layer_for_role_field(self, role_name: RoleName, field_name: str) -> ConfigLayerSource | None:
        winner: ConfigLayerSource | None = None
        for layer in ("global", "project", "repo"):
            agent_d = self.layer_agent_dicts.get(layer) or {}
            roles_d = agent_d.get("roles")
            if isinstance(roles_d, dict):
                role_d = roles_d.get(role_name)
                if isinstance(role_d, dict) and field_name in role_d and role_d[field_name] is not None:
                    winner = layer
        return winner

    def _highest_layer_for_default_field(self, field_name: str) -> ConfigLayerSource:
        winner: ConfigLayerSource = "builtin"
        for layer in ("global", "project", "repo"):
            agent_d = self.layer_agent_dicts.get(layer) or {}
            defaults_d = agent_d.get("defaults")
            if isinstance(defaults_d, dict) and field_name in defaults_d and defaults_d[field_name] is not None:
                winner = layer
        return winner

    def _overall_source(self, role_name: RoleName, field_sources: dict[str, str]) -> ConfigLayerSource:
        best_idx = 0
        for layer in ("global", "project", "repo"):
            agent_d = self.layer_agent_dicts.get(layer) or {}
            roles_d = agent_d.get("roles")
            if isinstance(roles_d, dict) and role_name in roles_d and roles_d[role_name]:
                best_idx = max(best_idx, _LAYER_ORDER.index(layer))
        for src in field_sources.values():
            if src in _LAYER_ORDER:
                best_idx = max(best_idx, _LAYER_ORDER.index(src))  # type: ignore[arg-type]
        return _LAYER_ORDER[best_idx]

    def resolve(self, role_name: RoleName, *, load_skills: bool = True) -> ResolvedRole:
        defaults = self.config.agent.defaults
        role_cfg: RoleConfig = self.config.agent.roles.get(role_name) or RoleConfig()
        field_sources: dict[str, str] = {}

        # 1. CLI
        cli: AgentName = role_cfg.cli or defaults.cli
        cli_role_src = self._highest_layer_for_role_field(role_name, "cli")
        field_sources["cli"] = cli_role_src or self._highest_layer_for_default_field("cli")

        # 2. Model & reasoning_effort (only inherit defaults when CLI matches defaults.cli!)
        same_cli_as_defaults = cli == defaults.cli
        if role_cfg.model is not None:
            model = role_cfg.model
            field_sources["model"] = self._highest_layer_for_role_field(role_name, "model") or "repo"
        elif same_cli_as_defaults and defaults.model is not None:
            model = defaults.model
            field_sources["model"] = self._highest_layer_for_default_field("model")
        else:
            model = None
            field_sources["model"] = "builtin"

        if role_cfg.reasoning_effort is not None:
            reasoning_effort = role_cfg.reasoning_effort
            field_sources["reasoning_effort"] = (
                self._highest_layer_for_role_field(role_name, "reasoning_effort") or "repo"
            )
        elif same_cli_as_defaults and defaults.reasoning_effort is not None:
            reasoning_effort = defaults.reasoning_effort
            field_sources["reasoning_effort"] = self._highest_layer_for_default_field("reasoning_effort")
        else:
            reasoning_effort = None
            field_sources["reasoning_effort"] = "builtin"

        # 3. Prompt & rules (role-scoped)
        prompt_parts: list[str] = []
        if role_name in self._frozen_prompts:
            prompt_parts.append(self._frozen_prompts[role_name])
        else:
            if role_cfg.prompt_file:
                prompt_parts.append(self._load_prompt_file(role_cfg.prompt_file))
            if role_cfg.prompt and role_cfg.prompt.strip():
                prompt_parts.append(role_cfg.prompt.strip())
        prompt_text = "\n\n".join(p for p in prompt_parts if p)
        if prompt_text:
            field_sources["prompt"] = (
                self._highest_layer_for_role_field(role_name, "prompt")
                or self._highest_layer_for_role_field(role_name, "prompt_file")
                or "repo"
            )
        if role_cfg.rules:
            field_sources["rules"] = self._highest_layer_for_role_field(role_name, "rules") or "repo"

        # 4. Skills
        skill_names = (
            _dedup_preserve([*defaults.skills, *role_cfg.skills])
            if role_cfg.inherit_skills
            else _dedup_preserve(list(role_cfg.skills))
        )
        if role_cfg.skills:
            field_sources["skills"] = self._highest_layer_for_role_field(role_name, "skills") or "repo"
        elif defaults.skills and role_cfg.inherit_skills:
            field_sources["skills"] = self._highest_layer_for_default_field("skills")
        else:
            field_sources["skills"] = "builtin"

        resolved_skills: tuple[ResolvedSkill, ...] = (
            self.skill_loader.load_skills(skill_names) if (load_skills and skill_names) else ()
        )

        # 5. Controlled MCPs (explicit per-role only)
        resolved_mcps: list[ResolvedMcp] = []
        for mcp_name in _dedup_preserve(list(role_cfg.mcps)):
            mcp_cfg = self.config.agent.mcps.get(mcp_name)
            if mcp_cfg is None:
                raise RoleResolutionError(
                    f"Role '{role_name}' references undeclared MCP server '{mcp_name}'"
                )
            if role_name in READONLY_ROLES and mcp_cfg.access != "read_only":
                raise RoleResolutionError(
                    f"Read-only role '{role_name}' cannot mount write-capable MCP '{mcp_name}'"
                )
            resolved_mcps.append(ResolvedMcp(name=mcp_name, config=mcp_cfg))
        if resolved_mcps:
            field_sources["mcps"] = self._highest_layer_for_role_field(role_name, "mcps") or "repo"
        else:
            field_sources["mcps"] = "builtin"

        # 6. Timeout & budget
        timeout_sec = role_cfg.timeout_sec or self.config.guardrails.step_timeout_sec
        max_budget_usd = (
            role_cfg.max_budget_usd
            if role_cfg.max_budget_usd is not None
            else self.config.guardrails.max_budget_usd
        )

        source = self._overall_source(role_name, field_sources)
        return ResolvedRole(
            role_name=role_name,
            cli=cli,
            model=model,
            reasoning_effort=reasoning_effort,
            prompt_text=prompt_text,
            rules=tuple(role_cfg.rules),
            skills=resolved_skills,
            mcps=tuple(resolved_mcps),
            timeout_sec=timeout_sec,
            max_budget_usd=max_budget_usd,
            source=source,
            field_sources=field_sources,
        )

    def resolve_all(self, *, load_skills: bool = True) -> dict[RoleName, ResolvedRole]:
        return {role: self.resolve(role, load_skills=load_skills) for role in ALL_ROLES}

    def build_snapshot(self, *, load_skills: bool = True) -> dict[str, Any]:
        resolved = self.resolve_all(load_skills=load_skills)
        return {
            "schema_version": "0.1",
            "defaults": self.config.agent.defaults.model_dump(mode="json"),
            "roles": {role: rr.to_snapshot_dict() for role, rr in resolved.items()},
        }
