from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agentforge.config.loader import build_role_resolver, load_config, save_config
from agentforge.config.schema import RoleConfig
from agentforge.prompts.guidance import GUIDANCE
from agentforge.reviews.versions import ReviewDatabase
from agentforge.server.app import create_app
from tests.integration.helpers import api_client, create_run, init_sample_git_repo, mock_workflow
from tests.mocks.mock_adapter import MockResponse, clean_review

TARGET = "prompts.stage3.code_review"
AFTER = "审查前检查结构化输出的必填字段，再核对变更。"


async def test_manual_review_project_and_shared_publication(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "reviews.db"
    monkeypatch.setenv("AGENTFORGE_REVIEW_DB", str(database))
    repo = init_sample_git_repo(tmp_path / "first")
    other = init_sample_git_repo(tmp_path / "second")
    prompts = []
    evaluated = 0

    def handler(delegation):
        nonlocal evaluated
        if delegation.step_key == "S3-CR":
            prompts.append(delegation.prompt)
            if len(prompts) == 1:
                return MockResponse(structured_output={"findings": "invalid"})
            return clean_review()
        if delegation.step_key == "Run-Review":
            evaluated += 1
            assert "step.error" in (delegation.workspace_path / "evidence/trace.jsonl").read_text()
            assert (delegation.workspace_path / "src/agentforge/stages/stage3.py").is_file()
            return MockResponse(
                structured_output={
                    "conclusion": "审查输出有一次格式错误，增加提交前检查。",
                    "evidence_ids": ["run"],
                    "suggestions": [
                        {
                            "kind": "configuration",
                            "title": "明确结构化输出要求",
                            "rationale": "审查结果第一次没有通过校验",
                            "verification": "验证审查首次校验通过",
                            "evidence_ids": ["run"],
                            "target": TARGET,
                            "after": AFTER,
                        }
                    ],
                }
            )
        return MockResponse()

    ctrl = mock_workflow(repo, handler)
    run = create_run(ctrl, "verify", "manual-review")
    app = create_app(ctrl, session_token="review-test")
    async with api_client(app, "review-test") as client:
        base = f"/api/runs/{run.run_id}/reviews"
        assert (await client.post(base)).status_code == 409
        await ctrl.execute_run(run.run_id)
        assert (await client.get(base)).json()["reviews"] == []
        assert evaluated == 0
        assert GUIDANCE["stage3.code_review"] in prompts[-1]

        first = await client.post(base)
        assert first.status_code == 202, first.text
        for _ in range(100):
            payload = (await client.get(base)).json()["reviews"][0]
            if payload["state"] != "running":
                break
            await asyncio.sleep(0.03)
        assert payload["state"] == "completed", payload
        assert evaluated == 1
        assert "score" not in payload
        suggestion = payload["suggestions"][0]
        url = f"{base}/{payload['id']}/suggestions/{suggestion['id']}"

        request = {"scope": "project"}
        preview = (await client.post(f"{url}/preview", json=request)).json()
        assert preview["before"] == GUIDANCE["stage3.code_review"]
        assert (
            await client.post(f"{url}/publish", json={**request, "token": "stale"})
        ).status_code == 409
        published = await client.post(f"{url}/publish", json={**request, "token": preview["token"]})
        assert published.status_code == 200, published.text
        assert (
            await client.post(f"{url}/publish", json={**request, "token": preview["token"]})
        ).json() == published.json()

        other_ctrl = mock_workflow(other, handler)
        db = ReviewDatabase(database)
        assert (
            db.snapshot(build_role_resolver(other), other_ctrl.default_project.project_id)
            .values[TARGET]
            .revision
            == 0
        )
        second = create_run(ctrl, "verify", "after-publication")
        await ctrl.execute_run(second.run_id)
        assert AFTER in prompts[-1]
        engine = ctrl._engine_for_run(run)
        old = engine.review_snapshot_path(run.run_slug).read_text()
        assert AFTER not in old

        share = {"scope": "shared", "synchronize_all": True}
        shared_preview = (await client.post(f"{url}/preview", json=share)).json()
        assert shared_preview["synchronize"] == [ctrl.default_project.project_id]
        promoted = await client.post(
            f"{url}/publish", json={**share, "token": shared_preview["token"]}
        )
        assert promoted.status_code == 200, promoted.text
        other_snapshot = db.snapshot(
            build_role_resolver(other), other_ctrl.default_project.project_id
        )
        assert other_snapshot.values[TARGET].value == AFTER
        assert other_snapshot.values[TARGET].revision == promoted.json()["revision"]

        history = (await client.get(f"{url}/versions")).json()
        assert len(history) == 3

        restore_request = {"scope": "shared", "revision": 0}
        restore_preview = (await client.post(f"{url}/restore", json=restore_request)).json()
        assert restore_preview["before"] == AFTER
        assert restore_preview["after"] == GUIDANCE["stage3.code_review"]
        restored = await client.post(
            f"{url}/restore", json={**restore_request, "token": restore_preview["token"]}
        )
        assert restored.status_code == 200, restored.text
        assert (
            db.snapshot(build_role_resolver(other), other_ctrl.default_project.project_id)
            .values[TARGET]
            .revision
            == 0
        )


@pytest.mark.parametrize("check_exit", [0, 1])
async def test_code_suggestion_creates_one_draft_only_after_confirmation(
    tmp_path: Path, monkeypatch, check_exit: int
) -> None:
    from agentforge.reviews import github

    monkeypatch.setenv("AGENTFORGE_REVIEW_DB", str(tmp_path / "reviews.db"))
    monkeypatch.setenv("AGENTFORGE_SOURCE_REPO", "internal/AgentForge")
    repo = init_sample_git_repo(tmp_path)
    commands: list[tuple[str, ...]] = []

    async def fake_command(path, *argv):
        commands.append(argv)
        if argv[:3] == ("gh", "pr", "list"):
            return "[]"
        if argv[:3] == ("gh", "repo", "view"):
            return '{"defaultBranchRef":{"name":"main"}}'
        if "clone" in argv:
            (Path(argv[-1]) / "src").mkdir(parents=True)
        if "ls-remote" in argv:
            assert "credential.helper=!gh auth git-credential" in argv
        if "rev-parse" in argv:
            return "base-sha"
        if "--name-only" in argv:
            return "src/agentforge/example.py"
        if argv[:3] == ("gh", "pr", "create"):
            assert "--draft" in argv and "internal/AgentForge" in argv
            body = Path(argv[-1]).read_text()
            assert "固定回归用例" in body
            assert f"Pytest（退出码 {check_exit}）" in body
            assert ("[Checks Failed]" in argv[argv.index("--title") + 1]) == bool(check_exit)
            assert body.startswith("**程序检查未通过") == bool(check_exit)
            commit_args = next(command for command in commands if "commit" in command)
            reports, status = github._previous_checks("Fix\n\n" + commit_args[-1])
            assert status == ("failed" if check_exit else "passed")
            assert f"Pytest（退出码 {check_exit}）" in reports
            return "https://github.com/internal/AgentForge/pull/7"
        return ""

    async def fake_verify(workspace):
        assert (workspace / "src").is_dir()
        return [github.CheckResult("Pytest", f"退出码 {check_exit}")]

    monkeypatch.setattr(github, "command", fake_command)
    monkeypatch.setattr(github, "verify", fake_verify)

    def handler(delegation):
        if delegation.step_key == "S3-CR":
            return clean_review()
        if delegation.step_key == "Run-Review":
            return MockResponse(
                structured_output={
                    "conclusion": "同类输出在一个入口没有校验。",
                    "evidence_ids": ["run"],
                    "suggestions": [
                        {
                            "kind": "code",
                            "title": "接入既有校验器",
                            "rationale": "该入口遗漏校验",
                            "verification": "运行固定回归用例",
                            "evidence_ids": ["run"],
                            "proposed_fix": "在入口调用现有校验器。",
                        }
                    ],
                }
            )
        if delegation.step_key == "Review-Implement":
            assert delegation.workspace_path.name == "source"
            assert "固定回归用例" in delegation.prompt
            return MockResponse(
                text_output="固定回归用例通过",
                custom_python_code="import os; assert '/draft-state/' in os.environ['AGENTFORGE_REVIEW_DB']",
            )
        return MockResponse()

    ctrl = mock_workflow(repo, handler)
    run = create_run(ctrl, "verify", "code-review")
    await ctrl.execute_run(run.run_id)
    app = create_app(ctrl, session_token="test-token")
    async with api_client(app, "test-token") as client:
        base = f"/api/runs/{run.run_id}/reviews"
        assert (await client.post(base)).status_code == 202
        for _ in range(100):
            report = (await client.get(base)).json()["reviews"][0]
            if report["state"] != "running":
                break
            await asyncio.sleep(0.03)
        assert report["state"] == "completed", report
        assert not commands
        item = report["suggestions"][0]
        path = f"{base}/{report['id']}/suggestions/{item['id']}/pull-request"
        assert (await client.post(path)).status_code == 202
        for _ in range(100):
            result = (await client.get(base)).json()["actions"][f"{report['id']}/{item['id']}/pr"]
            if result["status"] != "running":
                break
            await asyncio.sleep(0.03)
        assert result["url"] == "https://github.com/internal/AgentForge/pull/7", result
        assert (await client.post(path)).json() == result
        assert sum(argv[:3] == ("gh", "pr", "create") for argv in commands) == 1


async def test_first_run_migrates_project_settings_and_records_the_effective_role(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("AGENTFORGE_REVIEW_DB", str(tmp_path / "reviews.db"))
    repo = init_sample_git_repo(tmp_path)
    config = load_config(repo)
    config.guardrails.step_timeout_sec = 125
    config.guardrails.max_budget_usd = 2.5
    config.agent.roles["reviewer"] = RoleConfig(rules=["原项目审查规则"])
    save_config(repo, config)
    calls = []

    def handler(delegation):
        if delegation.step_key == "S3-CR":
            calls.append(delegation)
            return clean_review()
        return MockResponse()

    ctrl = mock_workflow(repo, handler)
    first = create_run(ctrl, "verify", "before-migration")
    await ctrl.execute_run(first.run_id)
    assert calls[-1].timeout_sec == 125
    assert calls[-1].max_budget_usd == 2.5
    assert "原项目审查规则" in calls[-1].prompt

    snapshot_path = ctrl._engine_for_run(first).run_state_dir(first.run_slug) / "role_snapshot.json"
    reviewer = json.loads(snapshot_path.read_text())["roles"]["reviewer"]
    assert reviewer["rules"] == ["原项目审查规则"]
    assert reviewer["timeout_sec"] == 125
    assert reviewer["max_budget_usd"] == 2.5
    assert ctrl.get_status(first.run_id).configuration_versions["roles.reviewer.rules"] > 0

    # Once imported, edits to legacy keys do not silently compete with AgentForge versions.
    config.agent.roles["reviewer"].rules = ["过期 YAML 的改动"]
    config.guardrails.step_timeout_sec = 450
    save_config(repo, config)
    second = create_run(ctrl, "verify", "after-migration")
    await ctrl.execute_run(second.run_id)
    assert calls[-1].timeout_sec == 125
    assert "原项目审查规则" in calls[-1].prompt
    assert "过期 YAML 的改动" not in calls[-1].prompt


def test_list_persists_interrupted_jobs_without_overwriting_completed_review(tmp_path, monkeypatch):
    from agentforge.kernel.store import utc_now_iso
    from agentforge.reviews.report import Review, Suggestion
    from agentforge.reviews.service import Action, ReviewService

    monkeypatch.setenv("AGENTFORGE_REVIEW_DB", str(tmp_path / "reviews.db"))
    ctrl = mock_workflow(init_sample_git_repo(tmp_path), lambda _: MockResponse())
    run = create_run(ctrl)
    service = ReviewService(lambda _: ctrl)
    item = Suggestion(
        id="item",
        kind="code",
        title="Fix",
        rationale="Failure observed",
        verification="Retest",
        evidence_ids=["run"],
        proposed_fix="Repair output validation",
    )

    def pending(review_id):
        return Review(
            id=review_id,
            run_id=run.run_id,
            project_id=run.project_id,
            run_revision=run.updated_at,
            created_at=utc_now_iso(),
            metrics=[],
            evidence=[],
            suggestions=[item],
        )

    interrupted = pending("interrupted")
    stale = pending("already-done")
    completed = stale.model_copy(update={"state": "completed", "conclusion": "完成"})
    with service.db.transaction() as conn:
        service._save_review(conn, interrupted)
        service._save_review(conn, completed)
        service._save_action(conn, interrupted, item, "pr", Action(status="running"))
    with service._lease(f"report-{run.run_id}"), service._lease(f"pr-{interrupted.id}-{item.id}"):
        listing = service.list(run.run_id)
        assert next(r for r in listing["reviews"] if r.id == interrupted.id).state == "running"
        assert listing["actions"][f"{interrupted.id}/{item.id}/pr"].status == "running"
    listing = service.list(run.run_id)
    assert next(r for r in listing["reviews"] if r.id == interrupted.id).state == "failed"
    assert service._recover_review(stale) == completed
    with service.db.transaction(write=False) as conn:
        assert service._review(conn, run.run_id, interrupted.id).state == "failed"
        assert service._action(conn, interrupted.id, item.id, "pr").status == "failed"


def test_preview_migrates_an_older_run_and_warns_once_on_legacy_config_edits(
    tmp_path,
    monkeypatch,
    caplog,
):
    from agentforge.kernel.store import utc_now_iso
    from agentforge.reviews.report import Review, Suggestion
    from agentforge.reviews.service import PublishOptions, ReviewService

    monkeypatch.setenv("AGENTFORGE_REVIEW_DB", str(tmp_path / "reviews.db"))
    repo = init_sample_git_repo(tmp_path)
    config = load_config(repo)
    config.agent.roles["reviewer"] = RoleConfig(rules=["旧规则"])
    save_config(repo, config)
    ctrl = mock_workflow(repo, lambda _: MockResponse())
    run = create_run(ctrl)
    ctrl.store.update_run(run.run_id, status="FAILED")
    run = ctrl.store.get_run(run.run_id)
    item = Suggestion(
        id="item",
        kind="configuration",
        title="Fix",
        rationale="Failure observed",
        verification="Retest",
        evidence_ids=["run"],
        target="roles.reviewer.rules",
        before=["旧规则"],
        after=["更新规则"],
    )
    report = Review(
        id="legacy",
        run_id=run.run_id,
        project_id=run.project_id,
        state="completed",
        run_revision=run.updated_at,
        created_at=utc_now_iso(),
        metrics=[],
        evidence=[],
        suggestions=[item],
    )
    service = ReviewService(lambda _: ctrl)
    with service.db.transaction() as conn:
        service._save_review(conn, report)

    options = PublishOptions(scope="project")
    preview = service.preview(run.run_id, report.id, item.id, options)
    assert preview.before == ["旧规则"]
    assert preview.after == ["更新规则"]
    assert "旧 YAML 受管配置已改动" not in caplog.text

    config.agent.roles["reviewer"].rules = ["过期配置里的新规则"]
    save_config(repo, config)
    for _ in range(2):
        assert service.preview(run.run_id, report.id, item.id, options).before == ["旧规则"]
    assert caplog.text.count("旧 YAML 受管配置已改动") == 1
    assert "roles.reviewer.rules" in caplog.text


@pytest.mark.parametrize(
    "web_exit, symlink", [(0, None), (1, None), (0, "mount"), (0, "destination")]
)
async def test_stage_draft_builds_from_staged_web_and_only_stages_fresh_assets(
    tmp_path,
    monkeypatch,
    web_exit,
    symlink,
):
    from agentforge.reviews import github
    from tests.integration.helpers import git_command

    repo = init_sample_git_repo(tmp_path)
    if symlink == "mount":
        mount = tmp_path / "mount"
        mount.symlink_to(tmp_path, target_is_directory=True)
        repo = mount / repo.name
    web = repo / "web"
    web.mkdir()
    (web / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (web / "index.html").write_text("before")
    dist = repo / github.UI_DIST
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("old build")
    (dist / "old.js").write_text("old bundle")
    git_command(repo, "add", "web", github.UI_DIST)
    git_command(repo, "commit", "-m", "Add embedded web fixture")
    base = git_command(repo, "rev-parse", "HEAD").strip()
    (web / "index.html").write_text("approved web source")
    (dist / "index.html").write_text("agent supplied build")
    (dist / "leftover.js").write_text("ignore this")

    if symlink == "destination":
        original = repo / "redirected"
        dist.rename(original)
        dist.symlink_to(original, target_is_directory=True)

    async def fake_check(workspace, name, args, env):
        assert workspace != web
        assert (workspace / "index.html").read_text() == "approved web source"
        if args[1] == "build" and not web_exit:
            generated = Path(args[-1])
            generated.mkdir()
            (generated / "index.html").write_text("program build")
            (generated / "font.woff2").write_bytes(b"font")
        return github.CheckResult(name, f"退出码 {web_exit if args[1] == 'build' else 0}")

    monkeypatch.setattr(github, "_check", fake_check)
    results = await github.stage_draft(repo, base)
    failed = bool(web_exit) or symlink == "destination"
    assert all(check.passed for check in results) == (not failed)
    if symlink == "destination":
        assert results[-1].status == "无法写入产物"
        assert (original / "index.html").read_text() == "agent supplied build"
    changed = git_command(repo, "diff", "--cached", "--name-only").splitlines()
    assert "web/index.html" in changed
    assert f"{github.UI_DIST}/leftover.js" not in changed
    if failed:
        assert changed == ["web/index.html"]
    else:
        assert f"{github.UI_DIST}/font.woff2" in changed
        assert f"{github.UI_DIST}/old.js" in changed
        assert git_command(repo, "show", f":{github.UI_DIST}/index.html") == "program build"
