"""Inspect available local tools without installing E2E dependencies."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from agentforge.config.loader import load_config
from agentforge.control.models import RuntimeDiagnostic
from agentforge.e2e.installation import runner_directory
from agentforge.kernel.git_manager import GitError, GitManager
from agentforge.kernel.process import resolve_argv


def runtime_diagnostic(root: Path) -> RuntimeDiagnostic:
    tools = {}
    for name in ("git", "node", "npm"):
        path = shutil.which(name)
        version = None
        if path:
            try:
                result = subprocess.run(
                    resolve_argv([path, "--version"]), capture_output=True, text=True, timeout=3
                )
                if result.returncode == 0:
                    version = result.stdout.strip()
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass
        tools[name] = {"path": path, "version": version}

    missing = {}
    try:
        config = load_config(root)
        for field in ("build", "lint", "self_check", "test", "e2e"):
            value = getattr(config.project, field)
            if value and not shutil.which(value[0]) and not (root / value[0]).is_file():
                missing[f"project.{field}"] = value[0]
        for i, value in enumerate(config.project.worktree_bootstrap.commands):
            if not shutil.which(value[0]) and not (root / value[0]).is_file():
                missing[f"project.worktree_bootstrap.commands[{i}]"] = value[0]
    except (OSError, ValueError) as exc:
        missing["config"] = str(exc)

    return RuntimeDiagnostic(
        system=platform.system(), python=sys.version.split()[0], repo_root=str(root),
        runner_path=str(runner_directory()),
        browser_cache=os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
        tools=tools, missing_commands=missing,
    )


def git_diagnostic(root: Path) -> tuple[bool, str, str | None, str | None]:
    try:
        branch, sha = GitManager(root).ensure_valid_non_empty_repo()
    except GitError as exc:
        return False, str(exc), None, None
    return True, "ok", branch, sha
