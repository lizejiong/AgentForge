"""Mandatory live CLI verification tests (@pytest.mark.live) from TD §9.5.

Run explicitly with `pytest -m live` on a machine where `claude` and/or `codex` CLIs are installed and logged in.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from agentforge.adapters.base import TaskDelegation
from agentforge.adapters.claude_code import ClaudeCodeAdapter
from agentforge.adapters.codex import CodexAdapter
from agentforge.adapters.runner import InvocationRunner
from agentforge.contracts.base import to_strict_json_schema
from agentforge.contracts.verify import FindingsPayload
from agentforge.control.controller import WorkflowController
from agentforge.control.models import RunRequest
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.lock import find_processes_using_dir
from tests.integration.helpers import init_sample_git_repo


@pytest.mark.live
@pytest.mark.asyncio
@pytest.mark.parametrize("cli_name", ["claude-code", "codex"])
async def test_live_readonly_protection(tmp_path: Path, cli_name: str) -> None:
    """TD §9.5 必测 ①: Run real read-only structured review; assert report returned AND
    temp worktree, main repo, and protected branches are 100% untouched.
    """
    binary = "claude" if cli_name == "claude-code" else "codex"
    if not shutil.which(binary):
        pytest.skip(f"{binary} CLI not installed on PATH")

    repo = init_sample_git_repo(tmp_path)
    git = GitManager(repo)
    orig_branch, base_sha = git.ensure_valid_non_empty_repo()
    _, integ_dir = git.create_integration_worktree("live-ro", base_sha)
    ro_wt = git.create_readonly_worktree("live-ro", "S3-CR", 1, base_sha)
    before = git.capture_main_repo_snapshot(orig_branch)

    ctrl = WorkflowController(repo_root=repo)
    run = ctrl.create_run(RunRequest(project_id=ctrl.default_project.project_id, entry_mode="verify", hitl_mode="auto"))
    runner = InvocationRunner(ctrl.store, repo / ".agentforge" / "state", run.run_slug)
    adapter = ClaudeCodeAdapter() if cli_name == "claude-code" else CodexAdapter()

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
@pytest.mark.asyncio
@pytest.mark.parametrize("cli_name", ["claude-code", "codex"])
async def test_live_cancel_leaves_zero_orphan_processes(tmp_path: Path, cli_name: str) -> None:
    """TD §9.5 必测 ②: Ask agent to spawn a background test process inside task worktree,
    issue cooperative cancel, and assert zero orphan processes remain and worktree is cleaned.
    """
    binary = "claude" if cli_name == "claude-code" else "codex"
    if not shutil.which(binary):
        pytest.skip(f"{binary} CLI not installed on PATH")

    repo = init_sample_git_repo(tmp_path)
    ctrl = WorkflowController(repo_root=repo)
    run = ctrl.create_run(RunRequest(project_id=ctrl.default_project.project_id, entry_mode="verify", hitl_mode="auto"))
    git = GitManager(repo)
    _, task_wt = git.create_task_worktree(run.run_slug, "TASK-LIVE", from_sha=run.base_commit_sha)
    runner = InvocationRunner(ctrl.store, repo / ".agentforge" / "state", run.run_slug)
    adapter = ClaudeCodeAdapter() if cli_name == "claude-code" else CodexAdapter()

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
    assert res.cleanup_confirmed is True
    assert find_processes_using_dir(task_wt) == []
