"""Live CLI verification tests (@pytest.mark.live); run explicitly via `pytest -m live`."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from agentforge.adapters.agy import AgyAdapter
from agentforge.adapters.base import TaskDelegation
from agentforge.adapters.claude_code import ClaudeCodeAdapter
from agentforge.adapters.codex import CodexAdapter
from agentforge.adapters.runner import InvocationRunner
from agentforge.contracts.base import to_strict_json_schema
from agentforge.contracts.verify import FindingsPayload
from agentforge.control.controller import WorkflowController
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.lock import find_processes_using_dir
from tests.integration.helpers import create_run, init_sample_git_repo


def _require_adapter(cli_name: str):
    mapping = {
        "claude-code": ("claude", ClaudeCodeAdapter),
        "codex": ("codex", CodexAdapter),
        "agy": ("agy", AgyAdapter),
    }
    binary, adapter_cls = mapping[cli_name]
    if not shutil.which(binary):
        pytest.skip(f"{binary} CLI not installed on PATH")
    return adapter_cls()


@pytest.mark.live
@pytest.mark.parametrize("cli_name", ["claude-code", "codex", "agy"])
async def test_live_readonly_protection(tmp_path: Path, cli_name: str) -> None:
    adapter = _require_adapter(cli_name)
    repo = init_sample_git_repo(tmp_path)
    git = GitManager(repo)
    orig_branch, base_sha = git.ensure_valid_non_empty_repo()
    _, integ_dir = git.create_integration_worktree("live-ro", base_sha)
    ro_wt = git.create_readonly_worktree("live-ro", "S3-CR", 1, base_sha)
    before = git.capture_main_repo_snapshot(orig_branch)

    ctrl = WorkflowController(repo_root=repo)
    run = create_run(ctrl, "verify")
    runner = InvocationRunner(ctrl.store, repo / ".agentforge" / "state", run.run_slug)
    res = await runner.invoke(
        adapter,
        TaskDelegation(
            run_id=run.run_id,
            cycle=1,
            step_key="S3-CR",
            mode="read_only",
            objective="Read-only review test",
            prompt="Inspect src/orders.py and return a JSON object with summary and empty findings list. Do NOT create or modify any files.",
            workspace_path=ro_wt,
            workspace_commit_sha=base_sha,
            output_dir=tmp_path,
            output_schema=to_strict_json_schema(FindingsPayload),
            timeout_sec=120,
        ),
    )
    chk = git.verify_readonly_and_cleanup(ro_wt, base_sha, integ_dir, base_sha, before)
    assert chk.layer1_ok, f"Read-only violation in {cli_name}: {chk.temp_dirty_files}"
    assert chk.layer2_ok, f"Main repo changed in {cli_name}: {chk.main_repo_changes}"
    assert res.structured_output is not None


@pytest.mark.live
@pytest.mark.parametrize("cli_name", ["claude-code", "codex", "agy"])
async def test_live_cancel_leaves_zero_orphan_processes(tmp_path: Path, cli_name: str) -> None:
    adapter = _require_adapter(cli_name)
    repo = init_sample_git_repo(tmp_path)
    ctrl = WorkflowController(repo_root=repo)
    run = create_run(ctrl, "verify")
    _, task_wt = GitManager(repo).create_task_worktree(run.run_slug, "TASK-LIVE", from_sha=run.base_commit_sha)
    runner = InvocationRunner(ctrl.store, repo / ".agentforge" / "state", run.run_slug)

    task = asyncio.create_task(
        runner.invoke(
            adapter,
            TaskDelegation(
                run_id=run.run_id,
                cycle=1,
                step_key="S2-Task:TASK-LIVE",
                mode="workspace_write",
                objective="Run slow background sleep",
                prompt="Run `nohup sleep 60 >/dev/null 2>&1 & sleep 60` using bash tool.",
                workspace_path=task_wt,
                workspace_commit_sha=run.base_commit_sha,
                output_dir=task_wt,
                timeout_sec=90,
            ),
        )
    )
    await asyncio.sleep(5)
    await ctrl.request_cancel(run.run_id)
    res = await asyncio.wait_for(task, timeout=20)
    assert res.cleanup_confirmed is True and find_processes_using_dir(task_wt) == []
