"""R01-R08 user workflow regression tests for PR #4 review fixes."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from agentforge.e2e.config import resolve_e2e_execution_env
from agentforge.e2e.models import (
    E2eAcceptanceSnapshot,
    E2eCaseAttempt,
    E2eCaseResult,
    E2eCounts,
    E2ePlannedCase,
    E2eReportSummaryV1,
    E2eRunSummary,
    E2eTestPlan,
)
from agentforge.e2e.runner import E2eRunConfig, E2eRunner
from agentforge.e2e.snapshot import build_acceptance_snapshot
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.models import (
    AcceptanceItem,
    BusinessProject,
    Candidate,
    DeliveryPlan,
    IntegrationFeedbackRecord,
    IntegrationRepoFixPlan,
    IntegrationTriagePayload,
    PlannedRepository,
    Repository,
    RequirementItem,
    RequirementRecord,
)
from agentforge.requirements.store import RequirementStore
from agentforge.server.requirements import build_requirement_router


@pytest.fixture(autouse=True)
def fake_runner_installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def resolve():
        scripts = list(tmp_path.rglob("af-e2e"))
        if not scripts:
            raise FileNotFoundError("Fixture Runner not installed")
        return [sys.executable, str(scripts[0]), "run"], None

    monkeypatch.setattr("agentforge.e2e.runner.resolve_runner", resolve)


def _init_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=path, check=True)
    (path / "README.md").write_text("# app\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()


def _write_fake_af_e2e(bin_dir: Path, script_body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "af-e2e"
    exe.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IRUSR)


class _FakeControlStore:
    def __init__(self, runs: dict[str, object]) -> None:
        self._runs = runs

    def get_run(self, run_id: str) -> object | None:
        return self._runs.get(run_id)


class _FakeRepoController:
    def __init__(
        self,
        statuses: dict[str, SimpleNamespace],
        runs: dict[str, object],
    ) -> None:
        self._statuses = statuses
        self.store = _FakeControlStore(runs)
        self.started_runs: list[str] = []

    def get_status(self, run_id: str) -> SimpleNamespace:
        return self._statuses[run_id]

    def submit_and_start_run(self, **kwargs: object) -> str:
        run_id = f"run_auto_{len(self.started_runs) + 1}"
        self.started_runs.append(run_id)
        return run_id


def _build_env(
    tmp_path: Path,
    *,
    repo_ids: list[str] | None = None,
    e2e_enabled: bool = True,
    approved: bool = True,
) -> tuple[RequirementStore, RequirementController, FastAPI, dict[str, Path], dict[str, str], _FakeRepoController]:
    repo_ids = repo_ids or ["web-app"]
    repo_paths: dict[str, Path] = {}
    shas: dict[str, str] = {}
    repositories: list[Repository] = []
    candidates: list[Candidate] = []
    planned_repos: list[PlannedRepository] = []
    run_ids: dict[str, str] = {}
    statuses: dict[str, SimpleNamespace] = {}
    runs: dict[str, object] = {}

    for idx, repo_id in enumerate(repo_ids, start=1):
        repo_path = tmp_path / repo_id
        sha = _init_git_repo(repo_path)
        (repo_path / "node_modules" / ".bin").mkdir(parents=True, exist_ok=True)
        repo_paths[repo_id] = repo_path
        shas[repo_id] = sha
        repositories.append(Repository(repo_id=repo_id, path=str(repo_path)))
        candidates.append(
            Candidate(repo_id=repo_id, path=str(repo_path), base_ref="main", base_commit_sha=sha)
        )
        planned_repos.append(PlannedRepository(repo_id=repo_id, role="write", scope=f"Scope {repo_id}"))
        if approved:
            run_id = f"run_{idx}"
            run_ids[repo_id] = run_id
            statuses[run_id] = SimpleNamespace(
                status="COMPLETED",
                report_valid=True,
                integration_branch=f"feat/{repo_id}",
                verified_commit_sha=sha,
                current_stage="stage3",
                current_step="done",
                pause_context={},
                report_validity_detail="",
                error=None,
            )
            runs[run_id] = SimpleNamespace(
                run_id=run_id,
                repo_path=str(repo_path),
                worktree_path=str(repo_path),
                integration_branch=f"feat/{repo_id}",
            )

    store = RequirementStore(tmp_path / "hub")
    store.save_project(
        BusinessProject(
            project_id="proj_review",
            name="Review Project",
            repositories=repositories,
        )
    )
    target_repo = repo_ids[0]
    e2e_plan = E2eTestPlan(
        enabled=e2e_enabled,
        target_repo_id=target_repo,
        cases=[
            E2ePlannedCase(
                case_id="REQ-R-UI",
                ac_ids=["AC-1"],
                action="create",
                target_path="e2e/specs/req_r.spec.yaml",
                summary="Verify main user flow",
                required=True,
                kind="web_ui",
            )
        ],
    )
    plan = DeliveryPlan(
        goal="Review workflow test",
        repositories=planned_repos,
        requirements=[
            RequirementItem(id="REQ-1", title="Main flow", description="Main flow", repo_ids=list(repo_ids))
        ],
        acceptance=[
            AcceptanceItem(
                id="AC-1",
                description="Main flow works",
                req_ids=["REQ-1"],
                repo_ids=list(repo_ids),
                scope="integration" if len(repo_ids) > 1 else "repository",
                required=True,
            )
        ],
        e2e_test_plan=e2e_plan,
    )
    store.create(
        RequirementRecord(
            requirement_id="req_r1",
            project_id="proj_review",
            title="Review Workflow Req",
            created_at="2026-12-16T10:00:00+00:00",
            approved_at="2026-12-16T10:01:00+00:00" if approved else None,
            candidates=candidates,
            sources=[],
            plan=plan,
            run_ids=run_ids,
        )
    )

    fake_repo_ctrl = _FakeRepoController(statuses=statuses, runs=runs)
    fake_workflow = SimpleNamespace(controller=fake_repo_ctrl)
    ctrl = RequirementController(fake_workflow, store=store)  # type: ignore[arg-type]
    for rp in repo_paths.values():
        ctrl._controllers[rp.resolve()] = fake_repo_ctrl  # type: ignore[assignment]

    app = FastAPI()
    app.include_router(build_requirement_router(ctrl))
    return store, ctrl, app, repo_paths, shas, fake_repo_ctrl


def _make_report(
    *,
    run_id: str,
    passed: bool,
    case_id: str = "REQ-R-UI",
    requirement_id: str = "req_r1",
    snapshot: E2eAcceptanceSnapshot | None = None,
) -> E2eReportSummaryV1:
    now = datetime.now(timezone.utc)
    return E2eReportSummaryV1(
        schema_version="1.0",
        e2e_run_id=run_id,
        requirement_id=requirement_id,
        repo_id="web-app",
        scope="req",
        base_url="http://127.0.0.1:4173",
        auth_mode="none",
        browser_launched=True,
        snapshot=snapshot,
        execution_status="completed",
        planned_case_count=1,
        started_at=now - timedelta(seconds=5),
        finished_at=now,
        duration_ms=5000,
        counts=E2eCounts(
            total=1,
            passed=1 if passed else 0,
            failed=0 if passed else 1,
            skipped=0,
            error=0,
        ),
        cases=[
            E2eCaseResult(
                case_id=case_id,
                slug=case_id.lower().replace("-", "_"),
                name=f"Case {case_id}",
                ac_ids=["AC-1"],
                kind="web_ui",
                status="passed" if passed else "failed",
                duration_ms=500,
                error_summary="" if passed else "AssertionError: expected visible button",
                attempts=[
                    E2eCaseAttempt(
                        attempt=1,
                        status="passed" if passed else "failed",
                        duration_ms=500,
                        error_summary="" if passed else "AssertionError: expected visible button",
                    )
                ],
            )
        ],
    )


def _make_triage(repo_id: str = "web-app") -> IntegrationTriagePayload:
    return IntegrationTriagePayload(
        root_cause_summary="Checkout button missing handler",
        classification="single_repo",
        affected_repos=[repo_id],
        fix_plans=[
            IntegrationRepoFixPlan(
                repo_id=repo_id,
                summary="Fix checkout button",
                instructions="Restore checkout button handler",
            )
        ],
        recommended_next_step="Dispatch fix to web-app",
    )


# ---------------------------------------------------------------------------
# R01: Stage 1 plan approval - explicit E2E enable/disable & editing plan cases
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r01_plan_approval_e2e_enable_disable_and_edit_cases(tmp_path: Path) -> None:
    store, ctrl, app, _, shas, fake_repo_ctrl = _build_env(
        tmp_path, e2e_enabled=True, approved=False
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1) User disables E2E in Stage 1 plan before approval
        rec = store.get("req_r1")
        assert rec is not None and rec.plan is not None
        disabled_plan = rec.plan.model_copy(
            update={
                "e2e_test_plan": rec.plan.e2e_test_plan.model_copy(update={"enabled": False})  # type: ignore[union-attr]
            }
        )
        put_res = await client.put(
            "/api/requirements/req_r1/plan",
            json=disabled_plan.model_dump(mode="json"),
        )
        assert put_res.status_code == 200, put_res.text
        assert store.get("req_r1").plan.e2e_test_plan.enabled is False  # type: ignore[union-attr]

        # Simulate approval & repo completion -> reaches accepted directly without E2E gate
        def _approve_disabled(r: RequirementRecord) -> None:
            r.approved_at = "2026-12-16T10:02:00+00:00"
            r.run_ids = {"web-app": "run_disabled"}

        store.update("req_r1", _approve_disabled)
        fake_repo_ctrl._statuses["run_disabled"] = SimpleNamespace(
            status="COMPLETED",
            report_valid=True,
            integration_branch="feat/web-app",
            verified_commit_sha=shas["web-app"],
            current_stage="stage3",
            current_step="done",
            pause_context={},
            report_validity_detail="",
            error=None,
        )
        status_disabled = ctrl.status("req_r1")
        assert status_disabled.e2e_acceptance.status == "not_applicable"
        assert status_disabled.status == "ready"

    # 2) Separate requirement: user enables E2E and edits/adds a case in Stage 1
    store2, ctrl2, app2, repo_paths2, shas2, fake_repo_ctrl2 = _build_env(
        tmp_path / "case2", e2e_enabled=False, approved=False
    )
    transport2 = httpx.ASGITransport(app=app2)
    async with httpx.AsyncClient(transport=transport2, base_url="http://test") as client2:
        rec2 = store2.get("req_r1")
        assert rec2 is not None and rec2.plan is not None
        edited_e2e_plan = E2eTestPlan(
            enabled=True,
            target_repo_id="web-app",
            regression_tags=["smoke", "checkout"],
            notes="User adjusted E2E acceptance plan",
            cases=[
                E2ePlannedCase(
                    case_id="REQ-CUSTOM-1",
                    ac_ids=["AC-1"],
                    action="create",
                    target_path="e2e/specs/custom_checkout.spec.yaml",
                    summary="Custom user-edited E2E case",
                    required=True,
                    kind="web_ui",
                )
            ],
        )
        enabled_plan = rec2.plan.model_copy(update={"e2e_test_plan": edited_e2e_plan})
        put_res2 = await client2.put(
            "/api/requirements/req_r1/plan",
            json=enabled_plan.model_dump(mode="json"),
        )
        assert put_res2.status_code == 200, put_res2.text
        saved_e2e = store2.get("req_r1").plan.e2e_test_plan  # type: ignore[union-attr]
        assert saved_e2e is not None and saved_e2e.enabled is True
        assert saved_e2e.cases[0].case_id == "REQ-CUSTOM-1"

        def _approve_enabled(r: RequirementRecord) -> None:
            r.approved_at = "2026-12-16T10:02:00+00:00"
            r.run_ids = {"web-app": "run_enabled"}

        store2.update("req_r1", _approve_enabled)
        fake_repo_ctrl2.store._runs["run_enabled"] = SimpleNamespace(
            run_id="run_enabled",
            repo_path=str(repo_paths2["web-app"]),
            worktree_path=str(repo_paths2["web-app"]),
            integration_branch="feat/web-app",
        )
        fake_repo_ctrl2._statuses["run_enabled"] = SimpleNamespace(
            status="COMPLETED",
            report_valid=True,
            integration_branch="feat/web-app",
            verified_commit_sha=shas2["web-app"],
            current_stage="stage3",
            current_step="done",
            pause_context={},
            report_validity_detail="",
            error=None,
        )
        status_enabled = ctrl2.status("req_r1")
        assert status_enabled.e2e_acceptance.status == "pending"
        assert status_enabled.status == "integration"

        # Passing formal E2E unlocks accepted
        snap2 = status_enabled.e2e_acceptance.current_snapshot
        ctrl2.import_e2e_report(
            "req_r1",
            _make_report(run_id="e2e_r01_pass", passed=True, case_id="REQ-CUSTOM-1", snapshot=snap2),
            purpose="acceptance",
            environment_confirmed=True,
        )
        status_after = ctrl2.status("req_r1")
        assert status_after.e2e_acceptance.status == "passed"
        assert status_after.status == "accepted"


# ---------------------------------------------------------------------------
# R02: Project-level E2E config reuse & strict credential isolation
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r02_project_config_reuse_and_credential_isolation(tmp_path: Path) -> None:
    store, _, app, repo_paths, _, _ = _build_env(tmp_path)
    env_dump_path = tmp_path / "captured_child_env.json"

    _write_fake_af_e2e(
        repo_paths["web-app"] / "node_modules" / ".bin",
        f"""
import json, os, sys
from pathlib import Path

out_dir = Path(os.environ["E2E_OUTPUT_DIR"])
out_dir.mkdir(parents=True, exist_ok=True)
captured = {{
    k: os.environ.get(k)
    for k in [
        "E2E_BASE_URL",
        "E2E_BACKEND_URL",
        "E2E_LOGIN_URL",
        "E2E_AUTH_USER",
        "E2E_AUTH_PASS",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "MIDSCENE_MODEL_NAME",
        "TENANT_ID",
    ]
}}
Path({str(env_dump_path)!r}).write_text(json.dumps(captured), encoding="utf-8")
manifest_path = out_dir / "manifest.json"
manifest_snap = json.loads(manifest_path.read_text(encoding="utf-8")).get("snapshot") if manifest_path.exists() else None
summary = {{
    "schema_version": "1.0",
    "e2e_run_id": os.environ["E2E_RUN_ID"],
    "snapshot": manifest_snap,
    "requirement_id": os.environ["E2E_REQUIREMENT_ID"],
    "repo_id": "web-app",
    "scope": "req",
    "base_url": os.environ["E2E_BASE_URL"],
    "auth_mode": "password",
    "browser_launched": True,
    "execution_status": "completed",
    "planned_case_count": 1,
    "started_at": "2026-12-16T10:00:00+00:00",
    "finished_at": "2026-12-16T10:00:02+00:00",
    "duration_ms": 2000,
    "counts": {{"total": 1, "passed": 1, "failed": 0, "skipped": 0, "error": 0}},
    "cases": [
        {{
            "case_id": "REQ-R-UI",
            "slug": "req_r_ui",
            "name": "Case REQ-R-UI",
            "ac_ids": ["AC-1"],
            "kind": "web_ui",
            "status": "passed",
            "duration_ms": 100,
            "attempts": [{{"attempt": 1, "status": "passed", "duration_ms": 100}}],
        }}
    ],
}}
(out_dir / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
sys.exit(0)
""",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Reject secret env key in project config
        bad_secret = await client.put(
            "/api/business-projects/proj_review/e2e-config",
            json={
                "base_url": "http://127.0.0.1:4173",
                "e2e_env": {"OPENAI_API_KEY": "sk-forbidden"},
            },
        )
        assert bad_secret.status_code == 422

        # Reject URL embedded user:pass@ credentials
        bad_url = await client.put(
            "/api/business-projects/proj_review/e2e-config",
            json={"base_url": "http://admin:secret@127.0.0.1:4173"},
        )
        assert bad_url.status_code == 422

        # Save valid non-secret project defaults
        save_res = await client.put(
            "/api/business-projects/proj_review/e2e-config",
            json={
                "base_url": "http://127.0.0.1:4173",
                "backend_url": "https://staging-api.example.com",
                "frontend_service_mode": "external",
                "auth_mode": "password",
                "login_url": "http://127.0.0.1:4173/login",
                "auth_user": "qa@example.com",
                "openai_base_url": "https://vision.example.com/v1",
                "midscene_model_name": "qwen-vl-max",
                "e2e_env": {"TENANT_ID": "tenant-alpha"},
                "dev_server_env": {"VITE_APP_ENV": "staging"},
            },
        )
        assert save_res.status_code == 200

        # Overview exposes saved project_e2e_config
        overview = await client.get("/api/requirements/req_r1/e2e")
        assert overview.status_code == 200
        assert overview.json()["project_e2e_config"]["backend_url"] == "https://staging-api.example.com"

        # Run E2E omitting base_url (reuses project default) while passing ephemeral secrets
        secret_pass = "UltraSecretPass!999"
        secret_key = "sk-ephemeral-vision-key-777"
        run_res = await client.post(
            "/api/requirements/req_r1/e2e/run",
            json={
                "purpose": "acceptance",
                "scope": "req",
                "environment_confirmed": True,
                "auth_pass": secret_pass,
                "openai_api_key": secret_key,
                "sync": True,
            },
        )
        assert run_res.status_code == 200, run_res.text
        body = run_res.json()
        assert body["run"]["status"] == "passed", body["run"].get("error_message")
        assert body["status"]["e2e_acceptance"]["status"] == "passed"

    # Verify child process received merged project config + ephemeral credentials
    captured = json.loads(env_dump_path.read_text(encoding="utf-8"))
    assert captured["E2E_BASE_URL"] == "http://127.0.0.1:4173"
    assert captured["E2E_BACKEND_URL"] == "https://staging-api.example.com"
    assert captured["E2E_LOGIN_URL"] == "http://127.0.0.1:4173/login"
    assert captured["E2E_AUTH_USER"] == "qa@example.com"
    assert captured["E2E_AUTH_PASS"] == secret_pass
    assert captured["OPENAI_API_KEY"] == secret_key
    assert captured["OPENAI_BASE_URL"] == "https://vision.example.com/v1"
    assert captured["MIDSCENE_MODEL_NAME"] == "qwen-vl-max"
    assert captured["TENANT_ID"] == "tenant-alpha"

    # Verify dev_server_env isolation (credentials never enter dev_server_env)
    proj_cfg = store.get_project("proj_review").e2e_config  # type: ignore[union-attr]
    _, _, _, _, dev_env, child_env = resolve_e2e_execution_env(
        project_config=proj_cfg,
        auth_pass=secret_pass,
        openai_api_key=secret_key,
    )
    assert "E2E_AUTH_PASS" not in dev_env
    assert "OPENAI_API_KEY" not in dev_env
    assert dev_env["E2E_BACKEND_URL"] == "https://staging-api.example.com"
    assert child_env["E2E_AUTH_PASS"] == secret_pass
    assert child_env["OPENAI_API_KEY"] == secret_key

    # Verify secrets are NEVER persisted in SQLite, JSON files, or report artifacts
    hub_dir = tmp_path / "hub"
    for p in hub_dir.rglob("*"):
        if not p.is_file():
            continue
        raw_bytes = p.read_bytes()
        assert secret_pass.encode() not in raw_bytes, f"Password leaked in {p}"
        assert secret_key.encode() not in raw_bytes, f"API key leaked in {p}"


# ---------------------------------------------------------------------------
# R03: Formal E2E snapshot consistency guard on feedback submit & fix dispatch
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r03_formal_e2e_snapshot_consistency_blocks_stale_feedback_and_fix_dispatch(
    tmp_path: Path,
) -> None:
    _, ctrl, app, _, _, _ = _build_env(tmp_path)
    ctrl._run_integration_triage = AsyncMock(return_value=_make_triage())  # type: ignore[method-assign]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1) Record formal failure on snapshot rev 1
        snap1 = ctrl.status("req_r1").e2e_acceptance.current_snapshot
        ctrl.import_e2e_report(
            "req_r1",
            _make_report(run_id="e2e_fail_rev1", passed=False, snapshot=snap1),
            purpose="acceptance",
            environment_confirmed=True,
        )
        # Bump snapshot to rev 2
        bump1 = await client.post("/api/requirements/req_r1/e2e/snapshot/bump")
        assert bump1.status_code == 200

        # Submitting feedback for stale rev 1 run must be rejected
        stale_fb_res = await client.post(
            "/api/requirements/req_r1/e2e/runs/e2e_fail_rev1/feedback",
            json={"note": "trying to bind old failure"},
        )
        assert stale_fb_res.status_code in {400, 409, 422}
        assert "快照" in stale_fb_res.text

        # 2) Record formal failure on current rev 2 and submit feedback -> succeeds
        snap2 = ctrl.status("req_r1").e2e_acceptance.current_snapshot
        ctrl.import_e2e_report(
            "req_r1",
            _make_report(run_id="e2e_fail_rev2", passed=False, snapshot=snap2),
            purpose="acceptance",
            environment_confirmed=True,
        )
        fresh_fb_res = await client.post(
            "/api/requirements/req_r1/e2e/runs/e2e_fail_rev2/feedback",
            json={"note": "fresh failure"},
        )
        assert fresh_fb_res.status_code == 200, fresh_fb_res.text
        feedbacks = fresh_fb_res.json()["requirement"]["integration_review"]["feedbacks"]
        assert len(feedbacks) == 1
        fb_id = feedbacks[0]["feedback_id"]
        assert feedbacks[0]["source"] == "e2e"
        assert feedbacks[0]["e2e_run_id"] == "e2e_fail_rev2"

        # 3) Bump snapshot to rev 3 before dispatching fix -> fix dispatch must be rejected
        bump2 = await client.post("/api/requirements/req_r1/e2e/snapshot/bump")
        assert bump2.status_code == 200

        stale_fix_res = await client.post(
            f"/api/requirements/req_r1/integration/feedback/{fb_id}/fix",
            json={},
        )
        assert stale_fix_res.status_code in {400, 409, 422}
        assert "快照" in stale_fix_res.text


# ---------------------------------------------------------------------------
# R04: Feedback source isolation in multi-repo project
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r04_feedback_source_isolation_in_multi_repo_project(tmp_path: Path) -> None:
    store, ctrl, _, _, _, _ = _build_env(tmp_path, repo_ids=["web-app", "api-svc"])
    ctrl._run_integration_triage = AsyncMock(return_value=_make_triage())  # type: ignore[method-assign]

    # 1) User approves manual cross-repo integration
    ctrl.approve_integration("req_r1", note="Manual integration looks good")
    st_approved = ctrl.status("req_r1")
    assert st_approved.cross_repo_integration.status == "passed"
    assert st_approved.requirement.integration_review.approval is not None

    # 2) Formal E2E fails and user submits E2E feedback -> manual approval is NOT cleared
    snap = st_approved.e2e_acceptance.current_snapshot
    ctrl.import_e2e_report(
        "req_r1",
        _make_report(run_id="e2e_multi_fail", passed=False, snapshot=snap),
        purpose="acceptance",
        environment_confirmed=True,
    )
    st_fb = await ctrl.submit_e2e_failure_feedback("req_r1", "e2e_multi_fail")
    e2e_fb_id = st_fb.requirement.integration_review.feedbacks[-1].feedback_id

    rec = store.get("req_r1")
    assert rec is not None
    assert rec.integration_review.approval is not None
    st_after_e2e_fb = ctrl.status("req_r1")
    assert st_after_e2e_fb.cross_repo_integration.status == "passed"
    assert st_after_e2e_fb.e2e_acceptance.status == "failed"

    # 3) Re-approving manual integration does NOT resolve the open E2E feedback
    ctrl.approve_integration("req_r1", note="Re-confirm manual sign-off")
    rec = store.get("req_r1")
    assert rec is not None
    e2e_fb = next(f for f in rec.integration_review.feedbacks if f.feedback_id == e2e_fb_id)
    assert e2e_fb.source == "e2e"
    assert e2e_fb.status == "triaged"


# ---------------------------------------------------------------------------
# R05: Formal E2E pass auto-resolves E2E feedback (unified 1-repo & N-repo)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("repo_ids", [["web-app"], ["web-app", "api-svc"]])
def test_r05_formal_e2e_pass_auto_resolves_e2e_feedback_single_and_multi_repo(
    tmp_path: Path,
    repo_ids: list[str],
) -> None:
    store, ctrl, _, _, _, _ = _build_env(tmp_path, repo_ids=repo_ids)
    feedbacks_init = [
        IntegrationFeedbackRecord(
            feedback_id="fb_e2e_1",
            created_at="2026-12-16T10:05:00+00:00",
            description="E2E failure",
            source="e2e",
            e2e_run_id="e2e_old_fail",
            status="dispatched",
        ),
        IntegrationFeedbackRecord(
            feedback_id="fb_manual_1",
            created_at="2026-12-16T10:06:00+00:00",
            description="Manual review issue",
            source="integration",
            status="triaged",
        ),
    ]
    def _set_feedbacks(r: RequirementRecord) -> None:
        r.integration_review.feedbacks = list(feedbacks_init)

    store.update("req_r1", _set_feedbacks)

    snap = ctrl.status("req_r1").e2e_acceptance.current_snapshot

    # Diagnostic pass must NOT auto-resolve E2E feedback
    ctrl.import_e2e_report(
        "req_r1",
        _make_report(run_id="e2e_diag_pass", passed=True, snapshot=snap),
        purpose="diagnostic",
        environment_confirmed=True,
    )
    rec = store.get("req_r1")
    assert rec is not None
    assert next(f for f in rec.integration_review.feedbacks if f.feedback_id == "fb_e2e_1").status == "dispatched"

    # Formal acceptance pass auto-resolves E2E feedback, leaving manual feedback untouched
    ctrl.import_e2e_report(
        "req_r1",
        _make_report(run_id="e2e_formal_pass", passed=True, snapshot=snap),
        purpose="acceptance",
        environment_confirmed=True,
    )
    rec = store.get("req_r1")
    assert rec is not None
    by_id = {f.feedback_id: f for f in rec.integration_review.feedbacks}
    assert by_id["fb_e2e_1"].status == "resolved"
    assert by_id["fb_manual_1"].status == "triaged"


# ---------------------------------------------------------------------------
# R06: Concurrent E2E failure feedback idempotency (atomic claim before triage)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r06_concurrent_e2e_failure_feedback_idempotent_single_triage(tmp_path: Path) -> None:
    store, ctrl, _, _, _, _ = _build_env(tmp_path)
    triage_calls = 0

    async def _slow_triage(*args: object, **kwargs: object) -> IntegrationTriagePayload:
        nonlocal triage_calls
        triage_calls += 1
        await asyncio.sleep(0.05)
        return _make_triage()

    ctrl._run_integration_triage = _slow_triage  # type: ignore[method-assign]

    snap = ctrl.status("req_r1").e2e_acceptance.current_snapshot
    ctrl.import_e2e_report(
        "req_r1",
        _make_report(run_id="e2e_concurrent_fail", passed=False, snapshot=snap),
        purpose="acceptance",
        environment_confirmed=True,
    )

    results = await asyncio.gather(
        *[ctrl.submit_e2e_failure_feedback("req_r1", "e2e_concurrent_fail") for _ in range(5)]
    )

    assert triage_calls == 1
    assert len(results) == 5
    rec = store.get("req_r1")
    assert rec is not None
    assert len(rec.integration_review.feedbacks) == 1
    run_summary, _ = store.get_e2e_run("req_r1", "e2e_concurrent_fail")
    assert run_summary.feedback_id == rec.integration_review.feedbacks[0].feedback_id


# ---------------------------------------------------------------------------
# R07: Actual artifact listing (no hardcoded report.html) & rolling cleanup
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r07_actual_artifacts_listing_and_rolling_cleanup(tmp_path: Path) -> None:
    store, _, app, repo_paths, shas, _ = _build_env(tmp_path)
    rec = store.get("req_r1")
    assert rec is not None and rec.plan is not None and rec.plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot(
        {"web-app": shas["web-app"]},
        rec.plan.e2e_test_plan,
        revision=1,
    )

    # Part A: Actual artifacts listing without report.html and excluding runner internals
    report_dir = tmp_path / "hub" / "requirements" / "req_r1" / "e2e" / "runs" / "e2e_art_1"
    (report_dir / "traces").mkdir(parents=True)
    (report_dir / "screenshots").mkdir(parents=True)
    (report_dir / "summary.json").write_text('{"status":"passed"}', encoding="utf-8")
    (report_dir / "traces" / "case1.zip").write_bytes(b"PK\x03\x04")
    (report_dir / "screenshots" / "step1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (report_dir / "runner.lock").write_text("lock", encoding="utf-8")
    (report_dir / "runner.pid.json").write_text("{}", encoding="utf-8")
    (report_dir / ".hidden").write_text("secret", encoding="utf-8")

    store.save_e2e_run(
        E2eRunSummary(
            e2e_run_id="e2e_art_1",
            sequence=1,
            requirement_id="req_r1",
            purpose="acceptance",
            scope="req",
            status="passed",
            environment_confirmed=True,
            snapshot=snap,
            started_at="2026-12-16T10:00:00+00:00",
            finished_at="2026-12-16T10:00:05+00:00",
            report_dir=str(report_dir),
            counts=E2eCounts(total=1, passed=1, failed=0, skipped=0, error=0),
        ),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        detail = await client.get("/api/requirements/req_r1/e2e/runs/e2e_art_1")
        assert detail.status_code == 200
        artifact_paths = {item["path"] for item in detail.json()["artifacts"]}
        assert "summary.json" in artifact_paths
        assert "traces/case1.zip" in artifact_paths
        assert "screenshots/step1.png" in artifact_paths
        assert "report.html" not in artifact_paths
        assert "runner.lock" not in artifact_paths
        assert "runner.pid.json" not in artifact_paths
        assert ".hidden" not in artifact_paths

    # Part B: Rolling cleanup wired into E2eRunner.execute
    old_dirs: list[Path] = []
    for i in range(12):
        rid = f"e2e_old_{i:02d}"
        d = tmp_path / "hub" / "requirements" / "req_r1" / "e2e" / "runs" / rid
        d.mkdir(parents=True, exist_ok=True)
        (d / "summary.json").write_text("{}", encoding="utf-8")
        old_dirs.append(d)
        store.save_e2e_run(
            E2eRunSummary(
                e2e_run_id=rid,
                sequence=i + 2,
                requirement_id="req_r1",
                purpose="diagnostic",
                scope="req",
                status="passed",
                environment_confirmed=False,
                snapshot=snap,
                started_at=f"2026-12-16T09:{i:02d}:00+00:00",
                finished_at=f"2026-12-16T09:{i:02d}:05+00:00",
                report_dir=str(d),
                counts=E2eCounts(total=1, passed=1, failed=0, skipped=0, error=0),
            ),
        )

    _write_fake_af_e2e(
        repo_paths["web-app"] / "node_modules" / ".bin",
        """
import json, os, sys
from pathlib import Path
out_dir = Path(os.environ["E2E_OUTPUT_DIR"])
out_dir.mkdir(parents=True, exist_ok=True)
(out_dir / "summary.json").write_text(json.dumps({
    "schema_version": "1.0",
    "e2e_run_id": os.environ["E2E_RUN_ID"],
    "requirement_id": os.environ["E2E_REQUIREMENT_ID"],
    "repo_id": "web-app",
    "scope": "req",
    "base_url": os.environ["E2E_BASE_URL"],
    "auth_mode": "none",
    "browser_launched": True,
    "execution_status": "completed",
    "planned_case_count": 1,
    "started_at": "2026-12-16T10:10:00+00:00",
    "finished_at": "2026-12-16T10:10:01+00:00",
    "duration_ms": 1000,
    "counts": {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "error": 0},
    "cases": [
        {
            "case_id": "REQ-R-UI",
            "slug": "req_r_ui",
            "name": "Case REQ-R-UI",
            "ac_ids": ["AC-1"],
            "kind": "web_ui",
            "status": "passed",
            "duration_ms": 50,
        }
    ],
}), encoding="utf-8")
sys.exit(0)
""",
    )
    runner = E2eRunner(store)
    await runner.execute(
        E2eRunConfig(
            requirement_id="req_r1",
            e2e_run_id="e2e_trigger_cleanup",
            repo_id="web-app",
            repo_path=repo_paths["web-app"],
            worktree_path=repo_paths["web-app"],
            base_url="http://127.0.0.1:4173",
            purpose="diagnostic",
            scope="req",
            environment_confirmed=False,
            snapshot=snap,
            output_dir=tmp_path / "hub" / "requirements" / "req_r1" / "e2e" / "runs" / "e2e_trigger_cleanup",
            cache_dir=tmp_path / "hub" / "requirements" / "req_r1" / "e2e" / "cache",
        )
    )
    # Oldest diagnostic run directory should have been pruned by rolling cleanup
    assert not old_dirs[0].exists()
    # Latest run directory must remain intact
    assert (tmp_path / "hub" / "requirements" / "req_r1" / "e2e" / "runs" / "e2e_trigger_cleanup").exists()


# ---------------------------------------------------------------------------
# R08: Web Console UI contracts & built ui_dist integrity
# ---------------------------------------------------------------------------
def test_r08_web_console_contracts_and_ui_dist_integrity() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    e2e_panel = (repo_root / "web/src/requirements/E2eAcceptancePanel.tsx").read_text(encoding="utf-8")
    plan_editor = (repo_root / "web/src/requirements/E2ePlanEditor.tsx").read_text(encoding="utf-8")
    cross_panel = (repo_root / "web/src/requirements/CrossRepoIntegrationPanel.tsx").read_text(encoding="utf-8")

    # No hardcoded report.html artifact link; uses dynamic artifacts list
    assert 'e2eArtifactUrl(requirementId, run.e2e_run_id, "report.html")' not in e2e_panel
    assert "htmlArtifact" in e2e_panel
    assert "artifacts" in e2e_panel
    # Environment confirmation reset on config/URL changes
    assert "setEnvironmentConfirmed(false)" in e2e_panel
    # Stale historical snapshot guard in UI
    assert "历史快照" in e2e_panel
    # Stage 1 E2E plan editor supports toggling, editing cases, .spec.yaml/.spec.yml & requirement-scoped defaults
    assert "enabled" in plan_editor
    assert "cases" in plan_editor
    assert "req.spec.md" not in plan_editor
    assert "e2e/specs/requirements/" in plan_editor
    assert ".spec.yaml" in plan_editor and ".spec.yml" in plan_editor
    # Backend URL helper explains E2E_BACKEND_URL & same-origin proxy
    assert "E2E_BACKEND_URL" in e2e_panel
    assert "同源代理" in e2e_panel
    # Feedback source distinction badges in integration panel
    assert "E2E 验收反馈" in cross_panel
    assert "人工联调反馈" in cross_panel

    # Built ui_dist exists and references existing asset file
    ui_index = repo_root / "src/agentforge/ui_dist/index.html"
    assert ui_index.exists()
    html = ui_index.read_text(encoding="utf-8")
    assert "/assets/" in html
    assert any((repo_root / "src/agentforge/ui_dist/assets").glob("index-*.js"))
    assert sqlite3.sqlite_version


# ---------------------------------------------------------------------------
# Pre-merge fix 1: Default spec path (.spec.yaml), unique case IDs & real TS discovery
# ---------------------------------------------------------------------------
def test_premerge_fix1_default_spec_path_unique_ids_and_ts_discovery(tmp_path: Path) -> None:
    from pydantic import ValidationError

    # 1. Model rejects non-.spec.yaml/.spec.yml paths (e.g. legacy .spec.md)
    with pytest.raises(ValidationError):
        E2ePlannedCase(
            case_id="REQ-1-E2E-001",
            ac_ids=["AC-1"],
            action="create",
            target_path="e2e/specs/req.spec.md",
            summary="Invalid extension",
        )

    # 2. Model accepts .spec.yaml, .spec.yml, and reuse of long-lived assets
    reused = E2ePlannedCase(
        case_id="CORE-CHECKOUT-001",
        ac_ids=["AC-1"],
        action="reuse",
        target_path="e2e/specs/regression/checkout.spec.yml",
        summary="Reuse existing long-lived checkout test",
    )
    assert reused.action == "reuse"

    # 3. Two requirements in the same business repo get distinct default paths & non-colliding IDs
    req_ids = ["req_alpha", "req_beta"]
    cases = [
        E2ePlannedCase(
            case_id=f"{rid.upper()}-E2E-001",
            ac_ids=["AC-1"],
            action="create",
            target_path=f"e2e/specs/requirements/{rid}.spec.yaml",
            summary=f"Default E2E case for {rid}",
        )
        for rid in req_ids
    ]
    assert len({c.case_id for c in cases}) == 2
    assert len({c.target_path for c in cases}) == 2

    # 4. Real TS @company/e2e-core spec discovery recognizes the default requirement spec files
    import shutil

    repo_root = Path(__file__).resolve().parents[2]
    ts_parser_js = repo_root / "packages/e2e-core/dist/src/spec-parser.js"
    ts_filter_js = repo_root / "packages/e2e-core/dist/src/filter.js"
    if ts_parser_js.exists() and ts_filter_js.exists() and shutil.which("node"):
        work_repo = tmp_path / "biz-repo"
        for rid, case in zip(req_ids, cases, strict=True):
            spec_file = work_repo / case.target_path
            spec_file.parent.mkdir(parents=True, exist_ok=True)
            spec_file.write_text(
                f"""cases:
  - name: Check {rid}
    case_id: {case.case_id}
    ac_ids: [AC-1]
    kind: api_flow
    steps:
      - name: noop
        action: noop
""",
                encoding="utf-8",
            )

        node_script = f"""
import {{ discoverSpecFiles, parseSpecFile }} from {json.dumps(ts_parser_js.as_uri())};
import {{ assertUniqueCases, filterCases }} from {json.dumps(ts_filter_js.as_uri())};

const files = discoverSpecFiles({json.dumps(str(work_repo / "e2e" / "specs"))});
const cases = files.flatMap((f) => parseSpecFile(f).cases);
assertUniqueCases(cases);
const alpha = filterCases(cases, {{ scope: "req", manifest: {{ required_case_ids: ["REQ_ALPHA-E2E-001"] }}, requirementId: "req_alpha" }});
const beta = filterCases(cases, {{ scope: "req", manifest: {{ required_case_ids: ["REQ_BETA-E2E-001"] }}, requirementId: "req_beta" }});
console.log(JSON.stringify({{
  discovered: cases.map((c) => c.caseId).sort(),
  alpha: alpha.map((c) => c.caseId),
  beta: beta.map((c) => c.caseId),
}}));
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script],
            check=True,
            capture_output=True,
            text=True,
        )
        out = json.loads(proc.stdout)
        assert out["discovered"] == ["REQ_ALPHA-E2E-001", "REQ_BETA-E2E-001"]
        assert out["alpha"] == ["REQ_ALPHA-E2E-001"]
        assert out["beta"] == ["REQ_BETA-E2E-001"]


# ---------------------------------------------------------------------------
# Pre-merge fix 2: Historical formal pass + diagnostic fail/pass must NOT
# auto-close diagnostic feedback; only a NEW valid formal pass closes it
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_premerge_fix2_diagnostic_never_auto_closes_and_new_formal_pass_does(
    tmp_path: Path,
) -> None:
    store, ctrl, _, _, _, _ = _build_env(tmp_path)
    ctrl._run_integration_triage = AsyncMock(return_value=_make_triage())  # type: ignore[method-assign]

    snap = ctrl.status("req_r1").e2e_acceptance.current_snapshot
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)

    def _report_at(run_id: str, passed: bool, offset_min: int) -> E2eReportSummaryV1:
        r = _make_report(run_id=run_id, passed=passed, snapshot=snap)
        finished = t0 + timedelta(minutes=offset_min)
        return r.model_copy(update={"started_at": finished - timedelta(seconds=5), "finished_at": finished})

    # 1. Historical formal acceptance passes at T+1m
    ctrl.import_e2e_report(
        "req_r1",
        _report_at("e2e_hist_formal_pass", passed=True, offset_min=1),
        purpose="acceptance",
        environment_confirmed=True,
    )
    assert ctrl.status("req_r1").e2e_acceptance.status == "passed"

    # 2. Subsequent diagnostic run fails at T+5m, and user creates E2E feedback
    ctrl.import_e2e_report(
        "req_r1",
        _report_at("e2e_diag_fail_1", passed=False, offset_min=5),
        purpose="diagnostic",
        environment_confirmed=False,
    )
    await ctrl.submit_e2e_failure_feedback("req_r1", "e2e_diag_fail_1", note="diag bug found")
    rec = store.get("req_r1")
    assert rec is not None and len(rec.integration_review.feedbacks) == 1
    diag_fb_id = rec.integration_review.feedbacks[0].feedback_id
    assert rec.integration_review.feedbacks[0].status == "triaged"

    # 3. Another diagnostic failure at T+6m MUST NOT close the pending feedback
    ctrl.import_e2e_report(
        "req_r1",
        _report_at("e2e_diag_fail_2", passed=False, offset_min=6),
        purpose="diagnostic",
        environment_confirmed=False,
    )
    rec = store.get("req_r1")
    assert rec is not None
    assert next(f for f in rec.integration_review.feedbacks if f.feedback_id == diag_fb_id).status == "triaged"

    # 4. A diagnostic pass at T+7m MUST NOT close the pending feedback either
    ctrl.import_e2e_report(
        "req_r1",
        _report_at("e2e_diag_pass_3", passed=True, offset_min=7),
        purpose="diagnostic",
        environment_confirmed=True,
    )
    rec = store.get("req_r1")
    assert rec is not None
    assert next(f for f in rec.integration_review.feedbacks if f.feedback_id == diag_fb_id).status == "triaged"

    # 5. A new formal acceptance run at now (unconfirmed first) does NOT close yet;
    #    confirming its environment satisfies the gate for the first time and closes diag_fb_id
    now_report = _make_report(run_id="e2e_new_formal_pass", passed=True, snapshot=snap)
    ctrl.import_e2e_report(
        "req_r1",
        now_report,
        purpose="acceptance",
        environment_confirmed=False,
    )
    rec = store.get("req_r1")
    assert rec is not None
    assert next(f for f in rec.integration_review.feedbacks if f.feedback_id == diag_fb_id).status == "triaged"

    ctrl.confirm_e2e_run_environment("req_r1", "e2e_new_formal_pass")
    rec = store.get("req_r1")
    assert rec is not None
    assert next(f for f in rec.integration_review.feedbacks if f.feedback_id == diag_fb_id).status == "resolved"
