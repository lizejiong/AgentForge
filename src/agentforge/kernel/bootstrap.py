"""Run the configured dependency setup in a linked Git worktree."""

import hashlib
import json
import os
import subprocess
from pathlib import Path

from agentforge.config.loader import without_provider_credentials
from agentforge.kernel.filesystem import atomic_text
from agentforge.kernel.process import resolve_argv


def bootstrap_commands(commands: list[list[str]], cwd: Path, git_dir: Path | None) -> None:
    digest = hashlib.sha256(json.dumps(commands, ensure_ascii=False).encode()).hexdigest()
    marker = git_dir / "af-bootstrap-commands.sha256" if git_dir is not None else None
    if marker is not None and marker.is_file() and marker.read_text(encoding="utf-8").strip() == digest:
        return
    for command in commands:
        result = subprocess.run(resolve_argv(command, cwd=cwd), cwd=cwd, capture_output=True, text=True, timeout=600, env=without_provider_credentials(os.environ.copy()))
        if result.returncode:
            raise RuntimeError(f"worktree_bootstrap command failed ({command!r}): {result.stderr.strip()}")
    if marker is not None:
        atomic_text(marker, digest + "\n")
