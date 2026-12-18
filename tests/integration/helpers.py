"""Shared helpers for real temporary Git repository integration tests."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

import httpx
import yaml
from fastapi import FastAPI
from pydantic import BaseModel

from agentforge.adapters.base import TaskDelegation
from agentforge.config.loader import save_config
from agentforge.config.schema import AgentForgeConfig, GuardrailsConfig, ProjectCommandsConfig
from agentforge.control.controller import WorkflowController
from agentforge.control.models import RunRequest
from agentforge.kernel.store import RunRecord
from tests.mocks.mock_adapter import MockAgentAdapter, MockResponse

Artifact = TypeVar("Artifact", bound=BaseModel)


def git_command(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Dev", "-c", "user.email=dev@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def sample_order_source(status: str = "paid") -> str:
    return f"def create_order(amount: int) -> dict:\n    return {{'amount': amount, 'status': {status!r}}}\n"


def init_sample_git_repo(tmp_path: Path, test_cmd: list[str] | None = None) -> Path:
    """Create a brownfield Git repository with a Python module and passing pytest suite."""
    repo = tmp_path / "sample_repo"
    repo.mkdir(parents=True, exist_ok=True)

    git_command(repo, "init", "-b", "main")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "orders.py").write_text(sample_order_source(), encoding="utf-8")
    (repo / "tests" / "test_orders.py").write_text(
        "from src.orders import create_order\n\ndef test_create_order():\n    assert create_order(100)['status'] == 'paid'\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".agentforge/state/\n.agentforge/worktrees/\n__pycache__/\n", encoding="utf-8")

    effective_test_cmd = test_cmd if test_cmd is not None else [sys.executable, "-m", "pytest", "-q"]
    cfg = AgentForgeConfig(
        guardrails=GuardrailsConfig(hitl_mode="auto", max_parallel_worktrees=3, step_timeout_sec=60),
        project=ProjectCommandsConfig(test=effective_test_cmd),
    )
    save_config(repo, cfg)

    git_command(repo, "add", "-A")
    git_command(repo, "commit", "-m", "chore: initial brownfield repo")
    return repo


def mock_workflow(
    repo: Path,
    handler: Callable[[TaskDelegation], MockResponse],
    *,
    post_merge_commit_hook: Callable[[str, str], None] | None = None,
) -> WorkflowController:
    return WorkflowController(
        repo,
        adapter_factory=lambda name: MockAgentAdapter(name, handler),
        post_merge_commit_hook=post_merge_commit_hook,
    )


def create_run(
    controller: WorkflowController,
    entry_mode: str = "verify",
    slug: str | None = None,
    **overrides: Any,
) -> RunRecord:
    payload: dict[str, Any] = {
        "project_id": controller.default_project.project_id,
        "entry_mode": entry_mode,
        "hitl_mode": "auto",
        "slug_hint": slug,
    }
    if entry_mode == "manual" and "manual_spec_text" not in overrides:
        payload["manual_spec_text"] = "# Spec"
    payload.update(overrides)
    return controller.create_run(RunRequest(**payload))


def read_run_artifact(
    controller: WorkflowController, run_id: str, path: str, model: type[Artifact]
) -> Artifact:
    return model.model_validate(yaml.safe_load(controller.get_artifact(run_id, path).content))


def api_client(app: FastAPI, token: str | None = None) -> httpx.AsyncClient:
    headers = {"X-AF-Token": token} if token else {}
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=headers,
    )
