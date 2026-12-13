from __future__ import annotations

from pathlib import Path

import pytest

from agentforge.control.resolver import make_project_id
from agentforge.requirements.models import BusinessProject, Repository
from agentforge.requirements.store import RequirementStore
from agentforge.server.app import create_app
from tests.integration.helpers import api_client, init_sample_git_repo, mock_workflow


def _setup_app(tmp_path: Path, monkeypatch):
    repo = init_sample_git_repo(tmp_path / "orders-repo")
    monkeypatch.setenv("AGENTFORGE_REVIEW_DB", str(tmp_path / "run-reviews.db"))
    req_store = RequirementStore(tmp_path / "requirements")
    req_store.save_project(
        BusinessProject(
            project_id="commerce",
            name="电商核心",
            repositories=[Repository(repo_id="orders", path=repo, default_branch="main")],
        )
    )
    wf = mock_workflow(tmp_path / "state", [])
    app = create_app(wf, session_token="test-token", requirement_store=req_store)
    return app, make_project_id(repo)


@pytest.mark.asyncio
async def test_managed_config_crud_history_and_restore(tmp_path: Path, monkeypatch):
    app, repo_scope = _setup_app(tmp_path, monkeypatch)

    async with api_client(app) as client:
        client.headers["X-AF-Token"] = "test-token"
        # 1. GET shared returns all 31 managed items + shared & repo scopes
        resp = await client.get("/api/config/managed")
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["scope"] == "shared"
        assert len(payload["items"]) == 31
        scope_ids = [s["id"] for s in payload["scopes"]]
        assert "shared" in scope_ids
        assert repo_scope in scope_ids

        by_target = {item["target"]: item for item in payload["items"]}
        assert "prompts.stage1.td" in by_target
        assert by_target["steps.step_timeout_sec"]["default_value"] == 900
        assert by_target["steps.step_timeout_sec"]["is_overridden"] is False

        # 2. PUT updates steps.*, prompts.*, and roles.*.rules in shared scope
        put1 = await client.put(
            "/api/config/managed",
            json={
                "scope": "shared",
                "items": [
                    {"target": "steps.step_timeout_sec", "value": 1200},
                    {"target": "prompts.stage3.code_review", "value": "重点检查并发与事务回滚。"},
                    {"target": "roles.reviewer.rules", "value": ["检查金额精度", "检查幂等键"]},
                ],
            },
        )
        assert put1.status_code == 200
        updated = {item["target"]: item for item in put1.json()["items"]}
        assert updated["steps.step_timeout_sec"]["effective_value"] == 1200
        assert updated["steps.step_timeout_sec"]["is_overridden"] is True
        assert updated["steps.step_timeout_sec"]["source"] == "manual"
        assert updated["prompts.stage3.code_review"]["effective_value"] == "重点检查并发与事务回滚。"
        assert updated["roles.reviewer.rules"]["effective_value"] == ["检查金额精度", "检查幂等键"]

        # 3. Second edit creates a second history entry; history returns newest first
        put2 = await client.put(
            "/api/config/managed",
            json={
                "scope": "shared",
                "items": [{"target": "steps.step_timeout_sec", "value": 1500}],
            },
        )
        assert put2.status_code == 200
        hist = await client.get("/api/config/managed/steps.step_timeout_sec/history?scope=shared")
        assert hist.status_code == 200
        entries = hist.json()["entries"]
        assert len(entries) == 2
        assert entries[0]["value"] == 1500
        assert entries[1]["value"] == 1200

        # 4. Restore to the older revision (1200)
        restore_prev = await client.post(
            "/api/config/managed/steps.step_timeout_sec/restore",
            json={"scope": "shared", "revision": entries[1]["revision"]},
        )
        assert restore_prev.status_code == 200
        after_prev = {item["target"]: item for item in restore_prev.json()["items"]}
        assert after_prev["steps.step_timeout_sec"]["effective_value"] == 1200

        # 5. Repo scope inherits shared value until overridden, then resets back to inherited shared value
        repo_get = await client.get(f"/api/config/managed?scope={repo_scope}")
        assert repo_get.status_code == 200
        repo_items = {item["target"]: item for item in repo_get.json()["items"]}
        assert repo_items["steps.step_timeout_sec"]["effective_value"] == 1200
        assert repo_items["steps.step_timeout_sec"]["inherited_from"] == "shared"
        assert repo_items["steps.step_timeout_sec"]["is_overridden"] is False

        repo_put = await client.put(
            "/api/config/managed",
            json={
                "scope": repo_scope,
                "items": [{"target": "steps.step_timeout_sec", "value": 1800}],
            },
        )
        assert repo_put.status_code == 200
        repo_after = {item["target"]: item for item in repo_put.json()["items"]}
        assert repo_after["steps.step_timeout_sec"]["effective_value"] == 1800
        assert repo_after["steps.step_timeout_sec"]["is_overridden"] is True

        repo_reset = await client.post(
            "/api/config/managed/steps.step_timeout_sec/restore",
            json={"scope": repo_scope, "revision": None},
        )
        assert repo_reset.status_code == 200
        repo_restored = {item["target"]: item for item in repo_reset.json()["items"]}
        assert repo_restored["steps.step_timeout_sec"]["effective_value"] == 1200
        assert repo_restored["steps.step_timeout_sec"]["inherited_from"] == "shared"
        assert repo_restored["steps.step_timeout_sec"]["is_overridden"] is False

        # 6. Invalid values are rejected with 422
        bad = await client.put(
            "/api/config/managed",
            json={
                "scope": "shared",
                "items": [{"target": "steps.max_parallel_worktrees", "value": 99}],
            },
        )
        assert bad.status_code == 422
