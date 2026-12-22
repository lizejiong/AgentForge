"""Inspect available local tools without installing E2E dependencies."""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path

from agentforge.config.loader import load_config
from agentforge.config.schema import ProjectCommandsConfig
from agentforge.control.models import RuntimeDiagnostic
from agentforge.e2e.installation import runner_directory
from agentforge.kernel.concurrency import get_resource_limiter
from agentforge.kernel.git_manager import GitError, GitManager
from agentforge.kernel.process import UnsupportedCommandError, resolve_argv
from agentforge.kernel.sandbox import diagnose_sandbox


def diagnose_project_commands(
    root: Path, project: ProjectCommandsConfig,
) -> tuple[dict[str, str], dict[str, str]]:
    """Report missing executables and commands rejected by the process launcher."""
    commands = {
        f"project.{field}": getattr(project, field)
        for field in ("build", "lint", "self_check", "test", "e2e")
    }
    commands.update({
        f"project.worktree_bootstrap.commands[{i}]": command
        for i, command in enumerate(project.worktree_bootstrap.commands)
    })
    missing: dict[str, str] = {}
    unsupported: dict[str, str] = {}
    for field, command in commands.items():
        if not command:
            continue
        try:
            resolve_argv(command, cwd=root)
        except FileNotFoundError:
            missing[field] = command[0]
        except UnsupportedCommandError as exc:
            unsupported[field] = str(exc)
    return missing, unsupported


def _diagnose_tool(name: str, root: Path) -> dict[str, str | None]:
    path = version = error = None
    try:
        argv = resolve_argv([name, "--version"], cwd=root)
        path = argv[0]
        result = subprocess.run(argv, cwd=root, capture_output=True, text=True, timeout=3)
        if result.returncode == 0:
            version = result.stdout.strip()
        else:
            error = f"{name} --version exited with code {result.returncode}"
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        error = str(exc)
    return {"path": path, "version": version, "error": error}


def runtime_diagnostic(root: Path) -> RuntimeDiagnostic:
    tools = {name: _diagnose_tool(name, root) for name in ("git", "node", "npm")}
    try:
        config = load_config(root)
        missing, unsupported = diagnose_project_commands(root, config.project)
    except (OSError, ValueError) as exc:
        missing, unsupported = {"config": str(exc)}, {}

    return RuntimeDiagnostic(
        system=platform.system(), python=sys.version.split()[0], repo_root=str(root),
        runner_path=str(runner_directory()),
        browser_cache=os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
        tools=tools, missing_commands=missing, unsupported_commands=unsupported,
        sandbox=diagnose_sandbox(),
        concurrency=get_resource_limiter().snapshot(),
    )


def git_diagnostic(root: Path) -> tuple[bool, str, str | None, str | None]:
    try:
        branch, sha = GitManager(root).ensure_valid_non_empty_repo()
    except GitError as exc:
        return False, str(exc), None, None
    return True, "ok", branch, sha
