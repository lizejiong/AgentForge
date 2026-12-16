"""Idempotent `af e2e init` scaffolding for business Web repositories."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

import yaml

DEFAULT_CORE_PACKAGE_NAME = "@company/e2e-core"
DEFAULT_CORE_PACKAGE_SPEC = "^0.1.0"

E2E_SCRIPTS: dict[str, str] = {
    "e2e:preflight": "af-e2e preflight",
    "test:e2e:req": "af-e2e run --scope req --nodes-module e2e/nodes/index.mjs",
    "test:e2e:p0": "af-e2e run --scope p0 --nodes-module e2e/nodes/index.mjs",
    "test:e2e:all": "af-e2e run --scope all --nodes-module e2e/nodes/index.mjs",
}

E2E_GITIGNORE_ENTRIES: tuple[str, ...] = (
    "e2e/.env.local",
    "e2e/reports/",
    "e2e/.midscene_cache/",
)


@dataclass
class ScaffoldAction:
    path: str
    action: Literal["create", "update", "skip"]
    reason: str = ""


@dataclass
class ScaffoldResult:
    repo_root: Path
    package_manager: Literal["yarn", "pnpm", "npm"]
    dry_run: bool
    actions: list[ScaffoldAction] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    next_steps: list[str] = field(default_factory=list)


def detect_package_manager(repo_root: Path) -> Literal["yarn", "pnpm", "npm"]:
    if (repo_root / "yarn.lock").exists():
        return "yarn"
    if (repo_root / "pnpm-lock.yaml").exists():
        return "pnpm"
    return "npm"


def _is_machine_absolute_spec(spec: str) -> bool:
    raw = spec.strip()
    if raw.startswith(("file:", "link:", "portal:")):
        target = raw.split(":", 1)[1]
        if PurePosixPath(target).is_absolute() or bool(PureWindowsPath(target).drive):
            return True
    if PurePosixPath(raw).is_absolute() or bool(PureWindowsPath(raw).drive):
        return True
    return False


def _templates_root() -> Path:
    return Path(__file__).resolve().parent / "templates"


def scaffold_e2e_repo(
    repo_root: Path,
    *,
    core_spec: str = DEFAULT_CORE_PACKAGE_SPEC,
    dry_run: bool = False,
    force: bool = False,
) -> ScaffoldResult:
    """Scaffold E2E skeleton, package.json scripts/deps, .gitignore, and AgentForge config safely."""
    root = repo_root.resolve()
    if not root.exists() or not root.is_dir():
        raise ValueError(f"Target repository directory does not exist: {root}")

    if _is_machine_absolute_spec(core_spec):
        raise ValueError(
            "Refusing to write a developer machine absolute path into committed package.json. "
            "Use a registry version range (e.g. '^0.1.0') and link locally via `yarn link @company/e2e-core`."
        )

    pm = detect_package_manager(root)
    result = ScaffoldResult(repo_root=root, package_manager=pm, dry_run=dry_run)

    # 1. Copy template files idempotently
    tpl_root = _templates_root()
    for src_file in sorted(tpl_root.rglob("*")):
        if not src_file.is_file():
            continue
        rel = src_file.relative_to(tpl_root)
        dest = root / rel
        rel_str = rel.as_posix()
        if dest.exists() and not force:
            result.actions.append(ScaffoldAction(path=rel_str, action="skip", reason="already exists"))
            continue
        action_kind: Literal["create", "update"] = "update" if dest.exists() else "create"
        if not dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(src_file.read_bytes())
        result.actions.append(ScaffoldAction(path=rel_str, action=action_kind))

    # 2. Update package.json scripts & devDependencies without overwriting existing entries
    pkg_path = root / "package.json"
    if pkg_path.exists():
        pkg_data = json.loads(pkg_path.read_text(encoding="utf-8"))
        changed = False

        scripts = pkg_data.setdefault("scripts", {})
        if not isinstance(scripts, dict):
            raise ValueError("package.json 'scripts' field must be an object")
        for script_name, script_cmd in E2E_SCRIPTS.items():
            if script_name not in scripts:
                scripts[script_name] = script_cmd
                changed = True

        dev_deps = pkg_data.setdefault("devDependencies", {})
        if not isinstance(dev_deps, dict):
            raise ValueError("package.json 'devDependencies' field must be an object")
        deps = pkg_data.get("dependencies", {})
        already_declared = (
            DEFAULT_CORE_PACKAGE_NAME in dev_deps
            or (isinstance(deps, dict) and DEFAULT_CORE_PACKAGE_NAME in deps)
        )
        if not already_declared:
            dev_deps[DEFAULT_CORE_PACKAGE_NAME] = core_spec
            changed = True

        if changed:
            if not dry_run:
                pkg_path.write_text(
                    json.dumps(pkg_data, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
            result.actions.append(
                ScaffoldAction(path="package.json", action="update", reason="added e2e scripts/devDependency")
            )
        else:
            result.actions.append(
                ScaffoldAction(path="package.json", action="skip", reason="already configured")
            )
    else:
        result.warnings.append("package.json not found; skipped scripts and @company/e2e-core injection.")

    # 3. Ensure .gitignore protects local env, reports, and cache
    gi_path = root / ".gitignore"
    existing_lines = gi_path.read_text(encoding="utf-8").splitlines() if gi_path.exists() else []
    missing_entries = [entry for entry in E2E_GITIGNORE_ENTRIES if entry not in existing_lines]
    if missing_entries:
        if not dry_run:
            suffix = "\n" if existing_lines and existing_lines[-1] != "" else ""
            block = "\n".join(missing_entries) + "\n"
            content = ("\n".join(existing_lines) + "\n" if existing_lines else "") + suffix + block
            gi_path.write_text(content, encoding="utf-8")
        result.actions.append(
            ScaffoldAction(
                path=".gitignore",
                action="update" if gi_path.exists() else "create",
                reason="added e2e local ignore rules",
            )
        )
    else:
        result.actions.append(ScaffoldAction(path=".gitignore", action="skip", reason="already configured"))

    # 4. Inspect .agentforge/config.yaml: NEVER overwrite existing project.e2e; ensure e2e/** in test_file_patterns
    cfg_path = root / ".agentforge" / "config.yaml"
    if cfg_path.exists():
        cfg_data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        if isinstance(cfg_data, dict):
            project_cfg = cfg_data.get("project")
            if isinstance(project_cfg, dict) and project_cfg.get("e2e"):
                result.warnings.append(
                    "Detected existing non-empty `project.e2e` in .agentforge/config.yaml; "
                    "left untouched (Stage 3 is recommended to stay decoupled from post-delivery E2E)."
                )
            patterns = cfg_data.get("test_file_patterns")
            if isinstance(patterns, list) and "e2e/**" not in patterns:
                patterns.append("e2e/**")
                if not dry_run:
                    cfg_path.write_text(
                        yaml.safe_dump(cfg_data, sort_keys=False, allow_unicode=True),
                        encoding="utf-8",
                    )
                result.actions.append(
                    ScaffoldAction(
                        path=".agentforge/config.yaml",
                        action="update",
                        reason="added e2e/** to test_file_patterns",
                    )
                )
            else:
                result.actions.append(
                    ScaffoldAction(path=".agentforge/config.yaml", action="skip", reason="already protected")
                )

    result.next_steps = [
        f"Ensure Node.js >=22.19.0 is active, then link or install {DEFAULT_CORE_PACKAGE_NAME} ({pm} link {DEFAULT_CORE_PACKAGE_NAME} for local Phase 1 dev).",
        "Install Playwright browser & ffmpeg if running UI cases: npx playwright-core install chromium-headless-shell ffmpeg",
        f"Verify connectivity: E2E_BASE_URL=http://localhost:3000 {pm} run e2e:preflight",
    ]
    return result
