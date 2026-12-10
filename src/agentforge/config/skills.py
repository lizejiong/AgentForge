"""Protocol-layer Skill discovery, validation, and loading (repo > org > user)."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Sequence

import yaml

from agentforge.config.schema import SkillSettingsConfig, validate_skill_name

SkillScope = Literal["custom", "repo", "org", "user"]


class SkillLoadError(ValueError):
    """Raised when a configured skill is missing, malformed, or exceeds size limits."""


@dataclass(frozen=True)
class ResolvedSkill:
    name: str
    scope: SkillScope
    body: str
    sha256: str
    description: str = ""
    references_dir: Path | None = None

    def to_snapshot_dict(self) -> dict[str, str | bool]:
        return {
            "name": self.name,
            "scope": self.scope,
            "sha256": self.sha256,
            "has_references": self.references_dir is not None,
        }


def _parse_skill_markdown(raw_text: str) -> tuple[str, str]:
    """Parse optional YAML frontmatter and return (description, markdown_body)."""
    text = raw_text.lstrip("\ufeff")
    if text.startswith("---\n") or text.startswith("---\r\n"):
        lines = text.splitlines()
        end_idx: int | None = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            fm_raw = "\n".join(lines[1:end_idx])
            body = "\n".join(lines[end_idx + 1 :]).strip()
            desc = ""
            try:
                parsed = yaml.safe_load(fm_raw)
                if isinstance(parsed, dict) and parsed.get("description"):
                    desc = str(parsed["description"]).strip()
            except yaml.YAMLError:
                pass
            return desc, body
    return "", text.strip()


class SkillLoader:
    """Loads named skills from search roots in deterministic priority order."""

    def __init__(
        self,
        settings: SkillSettingsConfig | None = None,
        repo_root: Path | None = None,
        org_config_path: Path | None = None,
    ) -> None:
        self.settings = settings or SkillSettingsConfig()
        self.repo_root = repo_root.resolve() if repo_root else None
        self.org_config_path = org_config_path.resolve() if org_config_path else None

    def search_roots(self) -> list[tuple[SkillScope, Path]]:
        roots: list[tuple[SkillScope, Path]] = []
        seen: set[Path] = set()

        def _add(scope: SkillScope, path: Path) -> None:
            resolved = path.expanduser().resolve()
            if resolved not in seen:
                seen.add(resolved)
                roots.append((scope, resolved))

        for raw_custom in self.settings.paths:
            p = Path(raw_custom).expanduser()
            if not p.is_absolute() and self.repo_root is not None:
                p = self.repo_root / p
            _add("custom", p)

        if self.repo_root is not None:
            _add("repo", self.repo_root / ".agentforge" / "skills")

        if self.org_config_path is not None:
            _add("org", self.org_config_path.parent / "skills")

        hub_env = os.environ.get("AGENTFORGE_HUB")
        if hub_env:
            _add("org", Path(hub_env).expanduser() / "skills")

        _add("user", Path.home() / ".agentforge" / "skills")
        return roots

    def load_skill(self, name: str) -> ResolvedSkill:
        validate_skill_name(name)
        for scope, root in self.search_roots():
            skill_dir = root / name
            skill_file = skill_dir / "SKILL.md"
            if not skill_file.is_file():
                continue
            try:
                raw_text = skill_file.read_text(encoding="utf-8")
            except OSError as exc:
                raise SkillLoadError(f"Failed to read skill '{name}': {exc}") from exc

            description, body = _parse_skill_markdown(raw_text)
            if not body:
                raise SkillLoadError(f"Skill '{name}' has empty SKILL.md content")
            if len(body) > self.settings.max_chars_per_skill:
                raise SkillLoadError(
                    f"Skill '{name}' body length ({len(body)} chars) exceeds "
                    f"max_chars_per_skill ({self.settings.max_chars_per_skill})"
                )
            refs_dir = skill_dir / "references"
            resolved_refs = refs_dir.resolve() if refs_dir.is_dir() else None
            digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
            return ResolvedSkill(
                name=name,
                scope=scope,
                body=body,
                sha256=digest,
                description=description,
                references_dir=resolved_refs,
            )

        raise SkillLoadError(
            f"Skill '{name}' not found (expected '<skills-root>/{name}/SKILL.md' in repo, org, or ~/.agentforge/skills)"
        )

    def load_skills(self, names: Sequence[str]) -> tuple[ResolvedSkill, ...]:
        ordered: list[str] = []
        for n in names:
            if n not in ordered:
                ordered.append(n)
        loaded = [self.load_skill(n) for n in ordered]
        total_chars = sum(len(s.body) for s in loaded)
        if total_chars > self.settings.max_total_chars:
            raise SkillLoadError(
                f"Combined mounted skills length ({total_chars} chars across {len(loaded)} skills) "
                f"exceeds max_total_chars ({self.settings.max_total_chars})"
            )
        return tuple(loaded)

    def list_available_skills(self) -> list[dict[str, str]]:
        """Discover available skills across search roots without exposing host paths."""
        found: dict[str, dict[str, str]] = {}
        for scope, root in self.search_roots():
            if not root.is_dir():
                continue
            for entry in sorted(root.iterdir()):
                if not entry.is_dir():
                    continue
                skill_file = entry / "SKILL.md"
                if not skill_file.is_file():
                    continue
                name = entry.name
                if name in found:
                    continue
                try:
                    validate_skill_name(name)
                    desc, _ = _parse_skill_markdown(skill_file.read_text(encoding="utf-8"))
                except Exception:
                    continue
                found[name] = {
                    "name": name,
                    "scope": scope,
                    "description": desc,
                }
        return list(found.values())
