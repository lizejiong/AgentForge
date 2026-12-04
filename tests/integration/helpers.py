"""Shared helpers for real temporary Git repository integration tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from agentforge.config.loader import save_config
from agentforge.config.schema import AgentForgeConfig, GuardrailsConfig, ProjectCommandsConfig


def init_sample_git_repo(tmp_path: Path, test_cmd: str | None = None) -> Path:
    """Create a realistic brownfield Git repository with a Python module and passing pytest suite."""
    repo = tmp_path / "sample_repo"
    repo.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Dev",
            "GIT_AUTHOR_EMAIL": "dev@example.com",
            "GIT_COMMITTER_NAME": "Dev",
            "GIT_COMMITTER_EMAIL": "dev@example.com",
        }
    )

    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=str(repo), env=env, check=True, capture_output=True)

    _git("init", "-b", "main")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "orders.py").write_text(
        "def create_order(amount: int) -> dict:\n    return {'amount': amount, 'status': 'paid'}\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_orders.py").write_text(
        "from src.orders import create_order\n\ndef test_create_order():\n    assert create_order(100)['status'] == 'paid'\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".agentforge/state/\n.agentforge/worktrees/\n__pycache__/\n", encoding="utf-8")

    # Configure pytest using the current venv python so tests always resolve cleanly inside worktrees
    effective_test_cmd = test_cmd if test_cmd is not None else f"{sys.executable} -m pytest -q"
    cfg = AgentForgeConfig(
        guardrails=GuardrailsConfig(hitl_mode="auto", max_parallel_worktrees=3, step_timeout_sec=60),
        project=ProjectCommandsConfig(test=effective_test_cmd),
    )
    save_config(repo, cfg)

    _git("add", "-A")
    _git("commit", "-m", "chore: initial brownfield repo")
    return repo
