"""Run the configured dependency setup in a linked Git worktree."""

import hashlib
import json
import os
import subprocess
from pathlib import Path

from agentforge.config.toolchains import active_versions, apply_tools
from agentforge.kernel.filesystem import atomic_text
from agentforge.kernel.process import resolve_argv
from agentforge.kernel.sandbox import (
    apply_sandbox_cache_env,
    build_command_sandbox_spec,
    build_sanitized_command_env,
    resolve_sandbox_backend,
)


def bootstrap_commands(commands: list[list[str]], cwd: Path, git_dir: Path | None) -> None:
    versions = active_versions()
    # Keep legacy markers valid until a toolchain is explicitly selected.
    inputs = [commands, versions] if versions else commands
    digest = hashlib.sha256(json.dumps(inputs, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    marker = git_dir / "af-bootstrap-commands.sha256" if git_dir is not None else None
    if marker is not None and marker.is_file() and marker.read_text(encoding="utf-8").strip() == digest:
        return
    env = build_sanitized_command_env(os.environ)
    apply_tools(env)
    backend = resolve_sandbox_backend()
    if backend.name == "bwrap":
        apply_sandbox_cache_env(env)
    spec = build_command_sandbox_spec(cwd, network_mode="host")
    for command in commands:
        resolved = resolve_argv(command, env=env, cwd=cwd)
        launch = backend.wrap_command(resolved, spec)
        result = subprocess.run(launch, cwd=cwd, capture_output=True, text=True, timeout=600, env=env)
        if result.returncode:
            raise RuntimeError(f"worktree_bootstrap command failed ({command!r}): {result.stderr.strip()}")
    if marker is not None:
        atomic_text(marker, digest + "\n")
