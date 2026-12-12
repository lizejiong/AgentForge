from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from agentforge.config.loader import build_role_resolver, load_config, save_config
from agentforge.config.schema import RoleConfig
from agentforge.prompts.guidance import GUIDANCE
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.models import (
    AcceptanceItem,
    BusinessProject,
    CandidateRequest,
    DeliveryPlan,
    PlannedRepository,
    Repository,
    RequirementItem,
    RequirementRequest,
)
from agentforge.requirements.store import RequirementStore
from agentforge.reviews.report import (
    Diagnosis,
    Evidence,
    Review,
    ReviewRun,
    Subject,
    Suggestion,
    SuggestionDraft,
)
from agentforge.reviews.requirement import RequirementBundle
from agentforge.reviews.service import Action, PublishOptions, ReviewService
from agentforge.reviews.versions import SHARED, ReviewDatabase
from agentforge.server.app import create_app
from tests.integration.helpers import api_client, create_run, init_sample_git_repo, mock_workflow
from tests.mocks.mock_adapter import MockResponse, clean_review

TARGET = "prompts.stage3.code_review"
AFTER = "审查前检查结构化输出的必填字段，再核对变更。"


def _patch_py311_export_commit(monkeypatch) -> None:
    if sys.version_info >= (3, 12):
        return
    import subprocess
    import tarfile
    import tempfile

    from agentforge.requirements import controller as req_ctrl_mod
    from agentforge.requirements import workspace as req_ws_mod

    def compat_export_commit(
        repo_root: Path, commit: str, target: Path, *, read_only: bool = False
    ) -> None:
        target.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile() as archive:
            result = subprocess.run(
                ["git", "-C", str(repo_root), "archive", "--format=tar", commit],
                stdout=archive,
                stderr=subprocess.PIPE,
                check=True,
            )
            _ = result
            archive.seek(0)
            with tarfile.open(fileobj=archive, mode="r:") as tree:
                tree.extractall(target)
        if read_only:
            for path in target.rglob("*"):
                if not path.is_symlink():
                    path.chmod(path.stat().st_mode & ~0o222)
            target.chmod(target.stat().st_mode & ~0o222)

    monkeypatch.setattr(req_ws_mod, "export_commit", compat_export_commit)
    monkeypatch.setattr(req_ctrl_mod, "export_commit", compat_export_commit)


def _setup_two_repo_requirement(
    tmp_path: Path,
    monkeypatch,
    handler,
    *,
    include_unstarted: bool = False,
):
    monkeypatch.setenv("AGENTFORGE_REVIEW_DB", str(tmp_path / "reviews.db"))
    monkeypatch.setenv("AGENTFORGE_HUB", str(tmp_path / "hub"))
    payment = init_sample_git_repo(tmp_path / "payment")
    orders = init_sample_git_repo(tmp_path / "orders")
    repos_map: dict[str, Path] = {"payment": payment, "orders": orders}
    if include_unstarted:
        notify = init_sample_git_repo(tmp_path / "notify")
        repos_map["notify"] = notify

    ctrl = mock_workflow(payment, handler)
    store = RequirementStore(tmp_path / "hub")
    req_ctrl = RequirementController(ctrl, store)
    req_ctrl.save_project(
        BusinessProject(
            project_id="sales",
            name="订单系统",
            repositories=[
                Repository(repo_id=rid, path=str(path), base_ref="main")
                for rid, path in repos_map.items()
            ],
        )
    )
    record = req_ctrl.create(
        RequirementRequest(
            project_id="sales",
            title="后台发起订单退款",
            description="支持订单发起退款并同步支付渠道与订单状态",
            candidates=[
                CandidateRequest(repo_id=rid, role="write") for rid in repos_map
            ],
        ),
        [],
    )
    plan = DeliveryPlan(
        goal="支持订单发起退款并同步支付渠道与订单状态",
        repositories=[
            PlannedRepository(repo_id=rid, role="write", scope=f"{rid} 退款改动")
            for rid in repos_map
        ],
        requirements=[
            RequirementItem(
                id="REQ-REFUND",
                title="订单退款处理",
                description="完成支付退款并同步订单状态",
                repo_ids=list(repos_map),
            )
        ],
        acceptance=[
            AcceptanceItem(
                id="AC-PAYMENT",
                description="Payment supports refund",
                req_ids=["REQ-REFUND"],
                repo_ids=["payment"],
                scope="repository",
            ),
            AcceptanceItem(
                id="AC-ORDERS",
                description="Orders reflects refund",
                req_ids=["REQ-REFUND"],
                repo_ids=["orders"],
                scope="repository",
            ),
            *(
                [
                    AcceptanceItem(
                        id="AC-NOTIFY",
                        description="Notify sends refund notice",
                        req_ids=["REQ-REFUND"],
                        repo_ids=["notify"],
                        scope="repository",
                    )
                ]
                if include_unstarted
                else []
            ),
        ],
    )
    record = req_ctrl.approve(record.requirement_id, plan)
    return ctrl, req_ctrl, record, repos_map


def _attach_requirement_id(rctrl, run, requirement_id: str) -> None:
    engine = rctrl._engine_for_run(run)
    meta = engine.load_run_meta(run.run_slug)
    meta["requirement_id"] = requirement_id
    engine.save_run_meta(run.run_slug, meta)


async def _poll_review(client, url: str) -> dict:
    for _ in range(120):
        payload = (await client.get(url)).json()["reviews"][0]
        if payload["state"] != "running":
            return payload
        await asyncio.sleep(0.03)
    raise AssertionError("review did not finish in time")


async def test_manual_review_project_and_shared_publication(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "reviews.db"
    monkeypatch.setenv("AGENTFORGE_REVIEW_DB", str(database))
    monkeypatch.setenv("AGENTFORGE_HUB", str(tmp_path / "hub"))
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
            trace = (delegation.workspace_path / "evidence/repos/default/trace.jsonl").read_text()
            assert "step.error" in trace
            assert (delegation.workspace_path / "evidence/index.json").is_file()
            assert (delegation.workspace_path / "src/agentforge/stages/stage3.py").is_file()
            return MockResponse(
                structured_output={
                    "conclusion": "审查输出有一次格式错误，增加提交前检查。",
                    "evidence_ids": ["default:run"],
                    "suggestions": [
                        {
                            "kind": "configuration",
                            "scope": "repository",
                            "repo_ids": ["default"],
                            "basis_repo_id": "default",
                            "title": "明确结构化输出要求",
                            "rationale": "审查结果第一次没有通过校验",
                            "verification": "验证审查首次校验通过",
                            "evidence_ids": ["default:run"],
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
        resp = await client.post(base)
        assert resp.status_code == 409, resp.text
        await ctrl.execute_run(run.run_id)
        assert (await client.get(base)).json()["reviews"] == []
        assert evaluated == 0
        assert GUIDANCE["stage3.code_review"] in prompts[-1]

        first = await client.post(base)
        assert first.status_code == 202, first.text
        payload = await _poll_review(client, base)
        assert payload["state"] == "completed", payload
        assert evaluated == 1
        assert "score" not in payload
        assert payload["subject"] == {"kind": "run", "id": run.run_id}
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
        assert shared_preview["project_labels"][ctrl.default_project.project_id] == ctrl.default_project.name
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
    monkeypatch.setenv("AGENTFORGE_HUB", str(tmp_path / "hub"))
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
                    "evidence_ids": ["default:run"],
                    "suggestions": [
                        {
                            "kind": "code",
                            "scope": "source",
                            "title": "接入既有校验器",
                            "rationale": "该入口遗漏校验",
                            "verification": "运行固定回归用例",
                            "evidence_ids": ["default:run"],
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
        report = await _poll_review(client, base)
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

    monkeypatch.setenv("AGENTFORGE_REVIEW_DB", str(tmp_path / "reviews.db"))
    monkeypatch.setenv("AGENTFORGE_HUB", str(tmp_path / "hub"))
    ctrl = mock_workflow(init_sample_git_repo(tmp_path), lambda _: MockResponse())
    run = create_run(ctrl)
    req_ctrl = RequirementController(ctrl, RequirementStore(tmp_path / "hub"))
    service = ReviewService(req_ctrl)
    subject = Subject(kind="run", id=run.run_id)
    item = Suggestion(
        id="item",
        kind="code",
        scope="source",
        title="Fix",
        rationale="Failure observed",
        verification="Retest",
        evidence_ids=["default:run"],
        proposed_fix="Repair output validation",
    )

    def pending(review_id):
        return Review(
            id=review_id,
            subject=subject,
            runs=[
                ReviewRun(
                    repo_id="default",
                    run_id=run.run_id,
                    project_id=run.project_id,
                    run_revision=run.updated_at,
                    status=run.status,
                )
            ],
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
    with service._lease(service._lease_name(subject)), service._lease(
        f"pr-{interrupted.id}-{item.id}"
    ):
        listing = service.list(subject)
        assert next(r for r in listing["reviews"] if r.id == interrupted.id).state == "running"
        assert listing["actions"][f"{interrupted.id}/{item.id}/pr"].status == "running"
    listing = service.list(subject)
    assert next(r for r in listing["reviews"] if r.id == interrupted.id).state == "failed"
    assert service._recover_review(stale) == completed
    with service.db.transaction(write=False) as conn:
        assert service._review(conn, subject, interrupted.id).state == "failed"
        assert service._action(conn, interrupted.id, item.id, "pr").status == "failed"


def test_preview_migrates_an_older_run_and_warns_once_on_legacy_config_edits(
    tmp_path,
    monkeypatch,
    caplog,
):
    from agentforge.kernel.store import utc_now_iso

    monkeypatch.setenv("AGENTFORGE_REVIEW_DB", str(tmp_path / "reviews.db"))
    monkeypatch.setenv("AGENTFORGE_HUB", str(tmp_path / "hub"))
    repo = init_sample_git_repo(tmp_path)
    config = load_config(repo)
    config.agent.roles["reviewer"] = RoleConfig(rules=["旧规则"])
    save_config(repo, config)
    ctrl = mock_workflow(repo, lambda _: MockResponse())
    run = create_run(ctrl)
    ctrl.store.update_run(run.run_id, status="FAILED")
    run = ctrl.store.get_run(run.run_id)
    subject = Subject(kind="run", id=run.run_id)
    item = Suggestion(
        id="item",
        kind="configuration",
        scope="repository",
        repo_ids=["default"],
        basis_repo_id="default",
        title="Fix",
        rationale="Failure observed",
        verification="Retest",
        evidence_ids=["default:run"],
        target="roles.reviewer.rules",
        before=["旧规则"],
        after=["更新规则"],
    )
    report = Review(
        id="legacy",
        subject=subject,
        runs=[
            ReviewRun(
                repo_id="default",
                run_id=run.run_id,
                project_id=run.project_id,
                run_revision=run.updated_at,
                status=run.status,
            )
        ],
        state="completed",
        created_at=utc_now_iso(),
        metrics=[],
        evidence=[],
        suggestions=[item],
    )
    req_ctrl = RequirementController(ctrl, RequirementStore(tmp_path / "hub"))
    service = ReviewService(req_ctrl)
    with service.db.transaction() as conn:
        service._save_review(conn, report)

    options = PublishOptions(scope="project")
    preview = service.preview(subject, report.id, item.id, options)
    assert preview.before == ["旧规则"]
    assert preview.after == ["更新规则"]
    assert "旧 YAML 受管配置已改动" not in caplog.text

    config.agent.roles["reviewer"].rules = ["过期配置里的新规则"]
    save_config(repo, config)
    for _ in range(2):
        assert service.preview(subject, report.id, item.id, options).before == ["旧规则"]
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


# =============================================================================
# Requirement-level review tests (Sections 11 & 13)
# =============================================================================


async def test_requirement_review_collection_two_repos_unstarted_and_truncation(
    tmp_path: Path, monkeypatch
) -> None:
    from agentforge.reviews import report as report_mod

    monkeypatch.setattr(report_mod, "MAX_REPO_TRACE_ITEMS", 3)
    observed_index: dict = {}

    def handler(delegation):
        if delegation.step_key == "S3-CR":
            return clean_review()
        if delegation.step_key == "Run-Review":
            ws = delegation.workspace_path
            observed_index.update(json.loads((ws / "evidence/index.json").read_text()))
            assert (ws / "evidence/requirement/plan.yaml").is_file()
            assert (ws / "evidence/requirement/trace.jsonl").is_file()
            assert (ws / "evidence/repos/payment/trace.jsonl").is_file()
            assert (ws / "evidence/repos/orders/trace.jsonl").is_file()
            assert (ws / "evidence/repos/notify/trace.jsonl").is_file()
            return MockResponse(
                structured_output={
                    "conclusion": "payment 与 orders 已完成验证，notify 尚未启动。",
                    "evidence_ids": ["payment:run", "orders:run", "repo:notify"],
                    "repo_findings": {
                        "payment": "正常",
                        "orders": "正常",
                        "notify": "尚未启动运行。",
                    },
                    "cross_repo_findings": ["notify 仓库未启动，跨仓闭环尚未完成。"],
                    "suggestions": [],
                }
            )
        return MockResponse()

    ctrl, req_ctrl, record, repos = _setup_two_repo_requirement(
        tmp_path, monkeypatch, handler, include_unstarted=True
    )
    # Create & execute runs for payment and orders only; leave notify unstarted
    for rid in ("payment", "orders"):
        rctrl = req_ctrl._controller(req_ctrl._frozen_repositories(record)[rid])
        run = create_run(rctrl, "verify", f"req-{rid}")
        _attach_requirement_id(rctrl, run, record.requirement_id)
        await rctrl.execute_run(run.run_id)
        record.run_ids[rid] = run.run_id
    req_ctrl.store.update(record.requirement_id, lambda r: r.run_ids.update(record.run_ids))

    app = create_app(ctrl, session_token="req-token")
    async with api_client(app, "req-token") as client:
        base = f"/api/requirements/{record.requirement_id}/reviews"
        assert (await client.post(base)).status_code == 202
        review = await _poll_review(client, base)
        assert review["state"] == "completed", review
        assert review["subject"] == {"kind": "requirement", "id": record.requirement_id}

        runs_by_repo = {item["repo_id"]: item for item in review["runs"]}
        assert set(runs_by_repo) == {"payment", "orders", "notify"}
        assert runs_by_repo["notify"]["status"] == "NOT_STARTED"
        assert runs_by_repo["notify"]["run_id"] is None

        evidence_ids = [item["id"] for item in review["evidence"]]
        assert len(evidence_ids) == len(set(evidence_ids))
        assert "payment:run" in evidence_ids
        assert "orders:run" in evidence_ids
        assert "req:plan" in evidence_ids
        assert "repo:notify" in evidence_ids
        assert observed_index["truncated"].get("payment", 0) > 0
        assert observed_index["truncated"].get("orders", 0) > 0


async def test_requirement_review_trigger_rules_coverage_and_isolation(
    tmp_path: Path, monkeypatch
) -> None:
    gate = asyncio.Event()
    release = asyncio.Event()

    def handler(delegation):
        if delegation.step_key == "S3-CR":
            return clean_review()
        if delegation.step_key == "Run-Review":
            return MockResponse(
                structured_output={
                    "conclusion": "双仓执行完成，payment 审查通过。",
                    "evidence_ids": ["payment:run", "orders:run"],
                    "repo_findings": {"payment": "执行正常", "orders": "正常"},
                    "cross_repo_findings": [],
                    "suggestions": [],
                }
            )
        return MockResponse()

    ctrl, req_ctrl, record, _ = _setup_two_repo_requirement(tmp_path, monkeypatch, handler)
    # Also create a second unapproved requirement B for isolation checks
    record_b = req_ctrl.create(
        RequirementRequest(
            project_id="sales",
            title="需求 B",
            description="需求 B 说明",
            candidates=[CandidateRequest(repo_id="payment", role="write")],
        ),
        [],
    )
    app = create_app(ctrl, session_token="iso-token")
    async with api_client(app, "iso-token") as client:
        # Unapproved requirement -> 409
        assert (
            await client.post(f"/api/requirements/{record_b.requirement_id}/reviews")
        ).status_code == 409
        # Approved requirement with no runs -> 409
        base = f"/api/requirements/{record.requirement_id}/reviews"
        resp = await client.post(base)
        assert resp.status_code == 409, resp.text

        # Create payment (running/non-stopped) and orders (stopped)
        pay_ctrl = req_ctrl._controller(req_ctrl._frozen_repositories(record)["payment"])
        ord_ctrl = req_ctrl._controller(req_ctrl._frozen_repositories(record)["orders"])
        pay_run = create_run(pay_ctrl, "verify", "pay-run")
        ord_run = create_run(ord_ctrl, "verify", "ord-run")
        _attach_requirement_id(pay_ctrl, pay_run, record.requirement_id)
        _attach_requirement_id(ord_ctrl, ord_run, record.requirement_id)
        record.run_ids = {"payment": pay_run.run_id, "orders": ord_run.run_id}
        req_ctrl.store.update(record.requirement_id, lambda r: r.run_ids.update(record.run_ids))

        await ord_ctrl.execute_run(ord_run.run_id)
        # payment is still RUNNING/CREATED (not STOPPED) -> 409
        resp = await client.post(base)
        assert resp.status_code == 409, resp.text

        # Finish payment -> now all created runs are STOPPED (even though integration not accepted)
        await pay_ctrl.execute_run(pay_run.run_id)

        # Requirement-owned run accessing standalone /api/runs/{run_id}/reviews -> 409 with requirement_id
        blocked = await client.post(f"/api/runs/{pay_run.run_id}/reviews")
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["requirement_id"] == record.requirement_id

        # RunSnapshot exposes requirement_id
        snap = (await client.get(f"/api/runs/{pay_run.run_id}")).json()
        assert snap["requirement_id"] == record.requirement_id

        # Start requirement review -> 202, and duplicate start while running returns same review id
        first = await client.post(base)
        assert first.status_code == 202
        second = await client.post(base)
        assert second.status_code == 202
        assert second.json()["id"] == first.json()["id"]

        review = await _poll_review(client, base)
        assert review["state"] == "completed", review

        # Reverse coverage lookup for payment run
        cov = (await client.get(f"/api/runs/{pay_run.run_id}/review-coverage")).json()
        assert cov["requirement_id"] == record.requirement_id
        assert cov["latest_review"]["id"] == review["id"]
        assert cov["latest_review"]["repo_finding"] == "执行正常"

        # Cross-requirement isolation: accessing record A's review under record B -> 404
        iso = await client.get(
            f"/api/requirements/{record_b.requirement_id}/reviews/{review['id']}/suggestions/s1/versions"
        )
        assert iso.status_code == 404
    _ = gate, release


def test_requirement_review_validation_conflict_resolution_and_dedup(
    tmp_path: Path, monkeypatch
) -> None:
    ctrl, req_ctrl, record, _ = _setup_two_repo_requirement(
        tmp_path, monkeypatch, lambda _: MockResponse()
    )
    service = ReviewService(req_ctrl)
    pay_ctrl = req_ctrl._controller(req_ctrl._frozen_repositories(record)["payment"])
    ord_ctrl = req_ctrl._controller(req_ctrl._frozen_repositories(record)["orders"])
    db = ReviewDatabase()
    pay_cfg = db.snapshot(build_role_resolver(Path(pay_ctrl.default_project.local_root_path)), pay_ctrl.default_project.project_id)
    ord_cfg = db.snapshot(build_role_resolver(Path(ord_ctrl.default_project.local_root_path)), ord_ctrl.default_project.project_id)

    bundle = RequirementBundle(
        runs=[
            ReviewRun(
                repo_id="payment",
                run_id="r1",
                project_id=pay_ctrl.default_project.project_id,
                run_revision="t1",
                status="COMPLETED",
            ),
            ReviewRun(
                repo_id="orders",
                run_id="r2",
                project_id=ord_ctrl.default_project.project_id,
                run_revision="t2",
                status="COMPLETED",
            ),
        ],
        metrics=[],
        evidence=[
            Evidence(id="payment:run", detail="p", repo_id="payment"),
            Evidence(id="orders:run", detail="o", repo_id="orders"),
            Evidence(id="req:plan", detail="plan", repo_id=None),
        ],
        configurations={"payment": pay_cfg, "orders": ord_cfg},
    )
    report = Review(
        id="rev-test",
        subject=Subject(kind="requirement", id=record.requirement_id),
        runs=bundle.runs,
        created_at="2026-01-01T00:00:00Z",
        metrics=[],
        evidence=bundle.evidence,
    )
    diagnosis = Diagnosis(
        conclusion="综合诊断",
        evidence_ids=["payment:run", "nonexistent:id"],
        repo_findings={"payment": "有重试", "orders": "超时"},
        suggestions=[
            # 1 & 2: Same target + same after across two repos -> merged & promoted to shared
            SuggestionDraft(
                kind="configuration",
                scope="repository",
                repo_ids=["payment"],
                basis_repo_id="payment",
                title="缩短审查提示词-payment",
                rationale="payment 审查输出异常",
                verification="重跑验证",
                evidence_ids=["payment:run"],
                target=TARGET,
                after=AFTER,
            ),
            SuggestionDraft(
                kind="configuration",
                scope="repository",
                repo_ids=["orders"],
                basis_repo_id="orders",
                title="缩短审查提示词-orders",
                rationale="orders 审查输出异常",
                verification="重跑验证",
                evidence_ids=["orders:run"],
                target=TARGET,
                after=AFTER,
            ),
            # 3 & 4: Same target + different values with distinct basis_repo_id -> keep both
            SuggestionDraft(
                kind="configuration",
                scope="repository",
                repo_ids=["payment"],
                basis_repo_id="payment",
                title="提高 payment 编码超时",
                rationale="payment 构建慢",
                verification="重跑",
                evidence_ids=["payment:run"],
                target="steps.step_timeout_sec",
                after=1200,
            ),
            SuggestionDraft(
                kind="configuration",
                scope="repository",
                repo_ids=["orders"],
                basis_repo_id="orders",
                title="提高 orders 编码超时",
                rationale="orders 单测慢",
                verification="重跑",
                evidence_ids=["orders:run"],
                target="steps.step_timeout_sec",
                after=1500,
            ),
            # 5: Same target + different value + SAME basis_repo_id as #3 -> dropped
            SuggestionDraft(
                kind="configuration",
                scope="repository",
                repo_ids=["payment"],
                basis_repo_id="payment",
                title="再次修改 payment 编码超时",
                rationale="冲突建议",
                verification="重跑",
                evidence_ids=["payment:run"],
                target="steps.step_timeout_sec",
                after=1800,
            ),
            # 6: repository scope with 2 repo_ids -> discarded
            SuggestionDraft(
                kind="configuration",
                scope="repository",
                repo_ids=["payment", "orders"],
                basis_repo_id="payment",
                title="错误作用域",
                rationale="多仓却标为单仓",
                verification="重跑",
                evidence_ids=["payment:run"],
                target="steps.command_timeout_sec",
                after=1000,
            ),
            # 7: unknown evidence ID -> discarded
            SuggestionDraft(
                kind="configuration",
                scope="shared",
                repo_ids=["payment"],
                title="无证据建议",
                rationale="引用不存在的证据",
                verification="重跑",
                evidence_ids=["ghost:event:1"],
                target="steps.max_parallel_worktrees",
                after=1000,
            ),
            # 8 & 9: Duplicate source titles (punctuation/spaces differ) -> deduped to 1
            SuggestionDraft(
                kind="code",
                scope="source",
                repo_ids=["payment"],
                title="修复 JSON 解析失败！",
                rationale="payment 解析报错",
                verification="加单测",
                evidence_ids=["payment:run"],
                proposed_fix="在解析器中增加容错。",
            ),
            SuggestionDraft(
                kind="code",
                scope="source",
                repo_ids=["orders"],
                title="修复 JSON 解析失败",
                rationale="orders 解析报错",
                verification="加单测",
                evidence_ids=["orders:run"],
                proposed_fix="在解析器中增加容错。",
            ),
        ],
    )
    finalized = service._finalize(report, diagnosis, bundle)
    assert finalized.evidence_ids == ["payment:run"]

    # Check merged shared suggestion
    shared_items = [s for s in finalized.suggestions if s.target == TARGET]
    assert len(shared_items) == 1
    assert shared_items[0].scope == "shared"
    assert set(shared_items[0].repo_ids) == {"payment", "orders"}

    # Check two distinct basis_repo_id repository suggestions (and dropped 3rd conflict)
    timeout_items = [s for s in finalized.suggestions if s.target == "steps.step_timeout_sec"]
    assert len(timeout_items) == 2
    assert {s.basis_repo_id: s.after for s in timeout_items} == {"payment": 1200, "orders": 1500}

    # Invalid repository (>1 repo) and unknown evidence suggestions discarded
    assert not [s for s in finalized.suggestions if s.target == "steps.command_timeout_sec"]
    assert not [s for s in finalized.suggestions if s.target == "steps.max_parallel_worktrees"]

    # Source code suggestions deduplicated to 1 with merged repo_ids
    code_items = [s for s in finalized.suggestions if s.kind == "code"]
    assert len(code_items) == 1
    assert set(code_items[0].repo_ids) == {"payment", "orders"}


async def test_requirement_review_landing_staleness_and_pr_body(
    tmp_path: Path, monkeypatch
) -> None:
    from agentforge.reviews import github

    monkeypatch.setenv("AGENTFORGE_SOURCE_REPO", "internal/AgentForge")
    pr_bodies: list[str] = []

    async def fake_command(path, *argv):
        if argv[:3] == ("gh", "pr", "list"):
            return "[]"
        if argv[:3] == ("gh", "repo", "view"):
            return '{"defaultBranchRef":{"name":"main"}}'
        if "clone" in argv:
            (Path(argv[-1]) / "src").mkdir(parents=True)
        if "rev-parse" in argv:
            return "base-sha"
        if "--name-only" in argv:
            return "src/agentforge/example.py"
        if argv[:3] == ("gh", "pr", "create"):
            pr_bodies.append(Path(argv[-1]).read_text())
            return "https://github.com/internal/AgentForge/pull/42"
        return ""

    async def fake_verify(workspace):
        return [github.CheckResult("Pytest", "退出码 0")]

    monkeypatch.setattr(github, "command", fake_command)
    monkeypatch.setattr(github, "verify", fake_verify)

    def handler(delegation):
        if delegation.step_key == "S3-CR":
            return clean_review()
        if delegation.step_key == "Run-Review":
            return MockResponse(
                structured_output={
                    "conclusion": "payment 审查需要补充规则，orders 与 payment 共享超时需上调，且存在引擎问题。",
                    "evidence_ids": ["payment:run", "orders:run"],
                    "repo_findings": {"payment": "审查规则不足", "orders": "超时偏紧"},
                    "suggestions": [
                        {
                            "kind": "configuration",
                            "scope": "repository",
                            "repo_ids": ["payment"],
                            "basis_repo_id": "payment",
                            "title": "补充 payment 审查提示词",
                            "rationale": "payment 审查漏项",
                            "verification": "重跑 payment",
                            "evidence_ids": ["payment:run"],
                            "target": TARGET,
                            "after": AFTER,
                        },
                        {
                            "kind": "configuration",
                            "scope": "shared",
                            "repo_ids": ["payment", "orders"],
                            "title": "提高共享编码超时",
                            "rationale": "双仓构建耗时较长",
                            "verification": "重跑验证",
                            "evidence_ids": ["payment:run", "orders:run"],
                            "target": "steps.step_timeout_sec",
                            "after": 1200,
                        },
                        {
                            "kind": "code",
                            "scope": "source",
                            "repo_ids": ["payment", "orders"],
                            "title": "修复跨仓日志截断",
                            "rationale": "长日志被截断",
                            "verification": "运行回归单测",
                            "evidence_ids": ["payment:run", "orders:run"],
                            "proposed_fix": "在日志写入处放宽长度上限。",
                        },
                    ],
                }
            )
        if delegation.step_key == "Review-Implement":
            return MockResponse(text_output="修复完成")
        return MockResponse()

    ctrl, req_ctrl, record, _ = _setup_two_repo_requirement(tmp_path, monkeypatch, handler)
    pay_ctrl = req_ctrl._controller(req_ctrl._frozen_repositories(record)["payment"])
    ord_ctrl = req_ctrl._controller(req_ctrl._frozen_repositories(record)["orders"])

    # Pre-set a project override on orders for roles.coder.timeout_sec so recommended_synchronize triggers
    db = ReviewDatabase()
    with db.transaction() as conn:
        db.publish(
            conn,
            ord_ctrl.default_project.project_id,
            "steps.step_timeout_sec",
            1000,
            "test-override",
            "seed-sug",
        )

    for rid, rctrl in (("payment", pay_ctrl), ("orders", ord_ctrl)):
        run = create_run(rctrl, "verify", f"land-{rid}")
        _attach_requirement_id(rctrl, run, record.requirement_id)
        await rctrl.execute_run(run.run_id)
        record.run_ids[rid] = run.run_id
    req_ctrl.store.update(record.requirement_id, lambda r: r.run_ids.update(record.run_ids))

    app = create_app(ctrl, session_token="land-token")
    async with api_client(app, "land-token") as client:
        base = f"/api/requirements/{record.requirement_id}/reviews"
        assert (await client.post(base)).status_code == 202
        review = await _poll_review(client, base)
        assert review["state"] == "completed", review

        repo_sug = next(s for s in review["suggestions"] if s["scope"] == "repository")
        shared_sug = next(s for s in review["suggestions"] if s["scope"] == "shared")
        code_sug = next(s for s in review["suggestions"] if s["scope"] == "source")

        # 1. repository suggestion publishes to payment's project_id only
        repo_url = f"{base}/{review['id']}/suggestions/{repo_sug['id']}"
        prev = (await client.post(f"{repo_url}/preview", json={"scope": "project"})).json()
        pub = await client.post(
            f"{repo_url}/publish", json={"scope": "project", "token": prev["token"]}
        )
        assert pub.status_code == 200, pub.text
        assert (
            db.snapshot(
                build_role_resolver(Path(pay_ctrl.default_project.local_root_path)), pay_ctrl.default_project.project_id
            )
            .values[TARGET]
            .value
            == AFTER
        )
        assert (
            db.snapshot(
                build_role_resolver(Path(ord_ctrl.default_project.local_root_path)), ord_ctrl.default_project.project_id
            )
            .values[TARGET]
            .value
            != AFTER
        )

        # repository suggestion in requirement review cannot preview or restore as shared (409)
        assert (
            await client.post(f"{repo_url}/preview", json={"scope": "shared"})
        ).status_code == 409
        assert (
            await client.post(f"{repo_url}/restore", json={"scope": "shared", "revision": 0})
        ).status_code == 409

        # history & restore on repository suggestion use payment's project_id only
        hist = (await client.get(f"{repo_url}/versions")).json()
        assert hist and all(v["scope"] == pay_ctrl.default_project.project_id for v in hist)
        rprev = (
            await client.post(f"{repo_url}/restore", json={"scope": "project", "revision": 0})
        ).json()
        rdo = await client.post(
            f"{repo_url}/restore",
            json={"scope": "project", "revision": 0, "token": rprev["token"]},
        )
        assert rdo.status_code == 200

        # 2. shared suggestion cannot publish as project (409), and preview computes recommended_synchronize
        shared_url = f"{base}/{review['id']}/suggestions/{shared_sug['id']}"
        assert (
            await client.post(f"{shared_url}/preview", json={"scope": "project"})
        ).status_code == 409
        sprev = (await client.post(f"{shared_url}/preview", json={"scope": "shared"})).json()
        assert ord_ctrl.default_project.project_id in sprev["recommended_synchronize"]
        assert sprev["project_labels"][ord_ctrl.default_project.project_id] == "orders"

        # 3. PR body includes requirement ID, runs, and affected repos
        pr_url = f"{base}/{review['id']}/suggestions/{code_sug['id']}/pull-request"
        assert (await client.post(pr_url)).status_code == 202
        for _ in range(100):
            act = (await client.get(base)).json()["actions"][f"{review['id']}/{code_sug['id']}/pr"]
            if act["status"] != "running":
                break
            await asyncio.sleep(0.03)
        assert act["status"] == "completed", act
        assert pr_bodies
        assert record.requirement_id in pr_bodies[0]
        assert "payment" in pr_bodies[0] and "orders" in pr_bodies[0]
        assert record.run_ids["payment"] in pr_bodies[0]

        # 4. Staleness: updating any included run rejects preview/publish with 409
        pay_ctrl.store.update_run(record.run_ids["payment"], current_stage="DONE")
        stale = await client.post(f"{shared_url}/preview", json={"scope": "shared"})
        assert stale.status_code == 409
        assert "已变化" in stale.json()["detail"]


async def test_requirement_analysis_config_snapshot_and_cross_version_summary(
    tmp_path: Path, monkeypatch
) -> None:
    _patch_py311_export_commit(monkeypatch)
    analyst_prompts: list[str] = []
    review_prompts: list[str] = []

    def handler(delegation):
        if delegation.step_key == "R-Plan":
            analyst_prompts.append(delegation.prompt)
            return MockResponse(
                structured_output={
                    "goal": "分析退款需求",
                    "repositories": [
                        {"repo_id": "payment", "role": "write", "scope": "退款"},
                        {"repo_id": "orders", "role": "write", "scope": "订单"},
                    ],
                    "requirements": [
                        {
                            "id": "REQ-1",
                            "title": "退款",
                            "description": "完成退款",
                            "repo_ids": ["payment", "orders"],
                        }
                    ],
                    "acceptance": [
                        {
                            "id": "AC-1",
                            "description": "退款通过",
                            "req_ids": ["REQ-1"],
                            "repo_ids": ["payment"],
                            "scope": "repository",
                        },
                            {
                                "id": "AC-2",
                                "description": "订单状态同步通过",
                                "req_ids": ["REQ-1"],
                                "repo_ids": ["orders"],
                                "scope": "repository",
                            }
                    ],
                }
            )
        if delegation.step_key == "S3-CR":
            return clean_review()
        if delegation.step_key == "Run-Review":
            review_prompts.append(delegation.prompt)
            if len(review_prompts) == 1:
                return MockResponse(
                    structured_output={
                        "conclusion": "v1 需求拆分遗漏异常场景，建议补充分析规则。",
                        "evidence_ids": ["payment:run", "req:plan"],
                        "repo_findings": {"payment": "缺少异常边界说明", "orders": "正常"},
                        "suggestions": [
                            {
                                "kind": "configuration",
                                "scope": "requirement",
                                "repo_ids": ["payment", "orders"],
                                "title": "补充需求分析边界规则",
                                "rationale": "v1 PRD 缺少退款超时边界",
                                "verification": "下次分析包含异常边界",
                                "evidence_ids": ["req:plan"],
                                "target": "roles.analyst.rules",
                                "after": ["分析多仓需求时必须列出退款超时与幂等边界"],
                            }
                        ],
                    }
                )
            return MockResponse(
                structured_output={
                    "conclusion": "v2 已按上次建议补充异常边界，双仓顺利完成。",
                    "evidence_ids": ["payment:run"],
                    "repo_findings": {"payment": "正常", "orders": "正常"},
                    "suggestions": [],
                }
            )
        return MockResponse()

    ctrl, req_ctrl, v1_record, _ = _setup_two_repo_requirement(tmp_path, monkeypatch, handler)

    # Pre-publish a shared analyst rule to verify analyze() reads and freezes it (13.1)
    db = ReviewDatabase()
    with db.transaction() as conn:
        db.publish(
            conn,
            SHARED,
            "roles.analyst.rules",
            ["共享分析规则：必须明确跨仓接口契约"],
            "seed",
            "seed-sug",
        )

    # Create a draft requirement and run analyze()
    draft = req_ctrl.create(
        RequirementRequest(
            project_id="sales",
            title="分析配置验证",
            description="测试分析阶段读取已发布配置",
            candidates=[
                CandidateRequest(repo_id="payment", role="write"),
                CandidateRequest(repo_id="orders", role="write"),
            ],
        ),
        [],
    )
    await req_ctrl.analyze(draft.requirement_id)
    assert analyst_prompts
    assert "共享分析规则：必须明确跨仓接口契约" in analyst_prompts[-1]
    snap_file = req_ctrl.analysis_configuration_path(draft.requirement_id)
    assert snap_file.is_file()
    assert "共享分析规则：必须明确跨仓接口契约" in snap_file.read_text()

    # Now execute v1 runs and review v1
    for rid in ("payment", "orders"):
        rctrl = req_ctrl._controller(req_ctrl._frozen_repositories(v1_record)[rid])
        run = create_run(rctrl, "verify", f"v1-{rid}")
        _attach_requirement_id(rctrl, run, v1_record.requirement_id)
        await rctrl.execute_run(run.run_id)
        v1_record.run_ids[rid] = run.run_id
    req_ctrl.store.update(v1_record.requirement_id, lambda r: r.run_ids.update(v1_record.run_ids))

    app = create_app(ctrl, session_token="ver-token")
    async with api_client(app, "ver-token") as client:
        v1_base = f"/api/requirements/{v1_record.requirement_id}/reviews"
        assert (await client.post(v1_base)).status_code == 202
        v1_review = await _poll_review(client, v1_base)
        assert v1_review["state"] == "completed", v1_review
        req_sug = v1_review["suggestions"][0]
        assert req_sug["scope"] == "requirement"

        # Multi-repo requirement configuration suggestion only allows shared (409 on project)
        sug_url = f"{v1_base}/{v1_review['id']}/suggestions/{req_sug['id']}"
        assert (
            await client.post(f"{sug_url}/preview", json={"scope": "project"})
        ).status_code == 409
        sprev = (await client.post(f"{sug_url}/preview", json={"scope": "shared"})).json()
        spub = await client.post(
            f"{sug_url}/publish", json={"scope": "shared", "token": sprev["token"]}
        )
        assert spub.status_code == 200, spub.text

        # Revise v1 -> v2, execute runs, and review v2 (13.2 cross-version summary)
        v2_record = req_ctrl.revise(v1_record.requirement_id)
        v2_record = req_ctrl.approve(v2_record.requirement_id, v1_record.plan)
        for rid in ("payment", "orders"):
            rctrl = req_ctrl._controller(req_ctrl._frozen_repositories(v2_record)[rid])
            run = create_run(rctrl, "verify", f"v2-{rid}")
            _attach_requirement_id(rctrl, run, v2_record.requirement_id)
            await rctrl.execute_run(run.run_id)
            v2_record.run_ids[rid] = run.run_id
        req_ctrl.store.update(v2_record.requirement_id, lambda r: r.run_ids.update(v2_record.run_ids))

        v2_base = f"/api/requirements/{v2_record.requirement_id}/reviews"
        assert (await client.post(v2_base)).status_code == 202
        v2_review = await _poll_review(client, v2_base)
        assert v2_review["state"] == "completed", v2_review
        assert v2_review["previous_requirement_id"] == v1_record.requirement_id
        assert len(review_prompts) == 2
        assert "上一版本需求复盘摘要" in review_prompts[1]
        assert "v1 需求拆分遗漏异常场景" in review_prompts[1]
        assert "补充需求分析边界规则" in review_prompts[1]
        assert "shared(v" in review_prompts[1]
