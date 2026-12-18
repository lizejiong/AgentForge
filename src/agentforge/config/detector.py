"""Automatic project command and worktree bootstrap detector (JS/TS, Python, Go)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from agentforge.config.schema import (
    DEFAULT_PROTECTED_PATHS,
    DEFAULT_TEST_FILE_PATTERNS,
    ProjectCommandsConfig,
    WorktreeBootstrapConfig,
)


def _detect_js_ts(repo_root: Path) -> ProjectCommandsConfig | None:
    pkg_path = repo_root / "package.json"
    if not pkg_path.is_file():
        return None
    try:
        pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    scripts = pkg.get("scripts") or {}
    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}

    if (repo_root / "pnpm-lock.yaml").exists():
        pm = ["pnpm"]
        profile = "js-pnpm"
    elif (repo_root / "yarn.lock").exists():
        pm = ["yarn"]
        profile = "js-yarn"
    else:
        pm = ["npm", "run"]
        profile = "js-npm"

    def _run(name: str) -> list[str]:
        return [*pm, name]

    build_cmd = _run("build") if "build" in scripts else None
    lint_cmd = _run("lint") if "lint" in scripts else None
    e2e_cmd = _run("test:e2e") if "test:e2e" in scripts else (_run("e2e") if "e2e" in scripts else None)

    def _is_placeholder_npm_test(script: str) -> bool:
        low = script.lower()
        return not low or "error: no test specified" in low

    # Prefer the project's own scripts.test whenever defined so custom setup steps, env vars, and configs are preserved.
    test_cmd: list[str] | None = None
    raw_test_script = str(scripts.get("test", "")).strip()
    has_valid_test_script = "test" in scripts and not _is_placeholder_npm_test(raw_test_script)
    if has_valid_test_script:
        test_cmd = [pm[0], "test"]
    elif "vitest" in deps:
        test_cmd = ["npx", "vitest", "run"]
    elif "jest" in deps:
        test_cmd = ["npx", "jest"]

    npm_lock = (repo_root / "package-lock.json").is_file()
    symlinks = ["node_modules"] if not npm_lock and os.name != "nt" and (repo_root / "node_modules").exists() else []
    env_files = [f for f in (".env", ".env.local") if (repo_root / f).is_file()]

    return ProjectCommandsConfig(
        profile=profile,
        build=build_cmd,
        lint=lint_cmd,
        test=test_cmd,
        e2e=e2e_cmd,
        protected_paths=list(DEFAULT_PROTECTED_PATHS),
        test_file_patterns=list(DEFAULT_TEST_FILE_PATTERNS),
        worktree_bootstrap=WorktreeBootstrapConfig(
            symlinks=symlinks, env_files=env_files, commands=[["npm", "ci"]] if npm_lock else [],
        ),
    )


def _detect_python(repo_root: Path) -> ProjectCommandsConfig | None:
    pyproject = repo_root / "pyproject.toml"
    has_python = any(
        (repo_root / marker).exists()
        for marker in ("pyproject.toml", "pytest.ini", "setup.py", "requirements.txt")
    )
    if not has_python:
        return None

    pyproject_text = pyproject.read_text(encoding="utf-8", errors="ignore") if pyproject.is_file() else ""

    venv_pytest = repo_root / ".venv" / "bin" / "pytest"
    venv_ruff = repo_root / ".venv" / "bin" / "ruff"

    test_cmd = [".venv/bin/pytest"] if os.name != "nt" and venv_pytest.exists() else ["python", "-m", "pytest"]
    lint_cmd: list[str] | None = None
    if venv_ruff.exists() or "ruff" in pyproject_text:
        lint_cmd = [".venv/bin/ruff" if os.name != "nt" and venv_ruff.exists() else "ruff", "check", "."]

    symlinks = [".venv"] if os.name != "nt" and (repo_root / ".venv").exists() else []
    env_files = [f for f in (".env",) if (repo_root / f).is_file()]

    return ProjectCommandsConfig(
        profile="python",
        build=None,
        lint=lint_cmd,
        test=test_cmd,
        e2e=None,
        protected_paths=list(DEFAULT_PROTECTED_PATHS),
        test_file_patterns=list(DEFAULT_TEST_FILE_PATTERNS),
        worktree_bootstrap=WorktreeBootstrapConfig(symlinks=symlinks, env_files=env_files),
    )


def _detect_go(repo_root: Path) -> ProjectCommandsConfig | None:
    if not (repo_root / "go.mod").is_file():
        return None

    env_files = [f for f in (".env",) if (repo_root / f).is_file()]
    return ProjectCommandsConfig(
        profile="go",
        build=["go", "build", "./..."],
        lint=["go", "vet", "./..."],
        test=["go", "test", "./..."],
        e2e=None,
        protected_paths=list(DEFAULT_PROTECTED_PATHS),
        test_file_patterns=list(DEFAULT_TEST_FILE_PATTERNS),
        worktree_bootstrap=WorktreeBootstrapConfig(symlinks=[], env_files=env_files),
    )


def _detect_java(repo_root: Path) -> ProjectCommandsConfig | None:
    if (repo_root / "pom.xml").is_file():
        return ProjectCommandsConfig(
            profile="java-maven",
            build=["mvn", "-q", "-DskipTests", "compile"],
            test=["mvn", "-q", "test"],
            protected_paths=list(DEFAULT_PROTECTED_PATHS),
            test_file_patterns=list(DEFAULT_TEST_FILE_PATTERNS),
        )
    if (repo_root / "build.gradle").is_file() or (repo_root / "build.gradle.kts").is_file():
        gradle = "./gradlew" if (repo_root / "gradlew").is_file() else "gradle"
        return ProjectCommandsConfig(
            profile="java-gradle",
            build=[gradle, "compileJava"],
            test=[gradle, "test"],
            protected_paths=list(DEFAULT_PROTECTED_PATHS),
            test_file_patterns=list(DEFAULT_TEST_FILE_PATTERNS),
        )
    return None


def detect_project_config(repo_root: Path) -> ProjectCommandsConfig:
    """Auto-detect project build/lint/test commands and worktree bootstrap defaults.

    Priority: Python, JS/TS, Go, Java (matching common monorepo/single-repo layouts).
    """
    for detector in (_detect_python, _detect_js_ts, _detect_go, _detect_java):
        detected = detector(repo_root)
        if detected is not None:
            return detected
    return ProjectCommandsConfig()
