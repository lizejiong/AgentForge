"""Unit and API tests for Batch 2D: formal E2E execution API, cancel, artifact serving, failure feedback loop, lifespan recovery, and E2E asset prompts."""

from __future__ import annotations

import asyncio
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
from pydantic import ValidationError

from agentforge.e2e.models import (
    E2ePlannedCase,
    E2eRunSummary,
    E2eTestPlan,
)
from agentforge.e2e.runner import E2eRunConfig
from agentforge.e2e.snapshot import build_acceptance_snapshot
from agentforge.prompts.stage2 import build_plan_dag_prompt, build_task_coding_prompt
from agentforge.prompts.stage3 import build_code_review_prompt
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.models import (
    AcceptanceItem,
    BusinessProject,
    Candidate,
    DeliveryPlan,
    IntegrationTriagePayload,
    PlannedRepository,
    Repository,
    RequirementItem,
    RequirementRecord,
)
from agentforge.requirements.prd import render_repo_prd
from agentforge.requirements.store import RequirementStore
from agentforge.server.app import create_app
from agentforge.server.requirements import build_requirement_router

pytestmark = pytest.mark.usefixtures("fake_runner_installation")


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
    def __init__(self, statuses: dict[str, SimpleNamespace], runs: dict[str, object]) -> None:
        self._statuses = statuses
        self.store = _FakeControlStore(runs)

    def get_status(self, run_id: str) -> SimpleNamespace:
        return self._statuses[run_id]


def _setup_single_repo_env(
    tmp_path: Path,
) -> tuple[RequirementStore, RequirementController, FastAPI, Path, str]:
    repo_path = tmp_path / "web-app"
    sha = _init_git_repo(repo_path)
    (repo_path / "node_modules" / ".bin").mkdir(parents=True)

    store = RequirementStore(tmp_path / "hub")
    store.save_project(
        BusinessProject(
            project_id="proj_2d",
            name="Project 2D",
            repositories=[Repository(repo_id="web-app", path=str(repo_path))],
        )
    )
    e2e_plan = E2eTestPlan(
        enabled=True,
        target_repo_id="web-app",
        cases=[
            E2ePlannedCase(
                case_id="REQ-2D-UI",
                ac_ids=["AC-1"],
                action="create",
                target_path="e2e/specs/req2d.spec.yaml",
                summary="Verify checkout UI",
                required=True,
                kind="web_ui",
            )
        ],
    )
    plan = DeliveryPlan(
        goal="Batch 2D API test",
        repositories=[PlannedRepository(repo_id="web-app", role="write", scope="Frontend")],
        requirements=[
            RequirementItem(id="REQ-1", title="Checkout", description="Checkout flow", repo_ids=["web-app"])
        ],
        acceptance=[
            AcceptanceItem(
                id="AC-1",
                description="Checkout succeeds",
                req_ids=["REQ-1"],
                repo_ids=["web-app"],
                scope="repository",
                required=True,
            )
        ],
        e2e_test_plan=e2e_plan,
    )
    store.create(
        RequirementRecord(
            requirement_id="req_2d_1",
            project_id="proj_2d",
            title="Batch 2D E2E",
            created_at="2026-12-16T10:00:00+00:00",
            approved_at="2026-12-16T10:01:00+00:00",
            candidates=[
                Candidate(
                    repo_id="web-app",
                    path=str(repo_path),
                    base_ref="main",
                    base_commit_sha=sha,
                )
            ],
            sources=[],
            plan=plan,
            run_ids={"web-app": "run_2d_1"},
        )
    )

    fake_repo_ctrl = _FakeRepoController(
        statuses={
            "run_2d_1": SimpleNamespace(
                status="COMPLETED",
                report_valid=True,
                integration_branch="feat/2d",
                verified_commit_sha=sha,
                current_stage="stage3",
                current_step="done",
                pause_context={},
                report_validity_detail="",
                error=None,
            )
        },
        runs={"run_2d_1": SimpleNamespace(repo_path=str(repo_path))},
    )
    fake_workflow = SimpleNamespace(controller=fake_repo_ctrl)
    ctrl = RequirementController(fake_workflow, store=store)  # type: ignore[arg-type]
    ctrl._controllers[repo_path.resolve()] = fake_repo_ctrl  # type: ignore[assignment]

    app = FastAPI()
    app.include_router(build_requirement_router(ctrl))
    return store, ctrl, app, repo_path, sha


def test_e2e_run_config_acceptance_requires_snapshot_and_required_cases(tmp_path: Path) -> None:
    """Requirement #2: acceptance runs MUST provide snapshot and non-empty required_case_ids."""
    e2e_plan = E2eTestPlan(
        enabled=True,
        target_repo_id="web-app",
        cases=[
            E2ePlannedCase(
                case_id="CASE-1",
                ac_ids=["AC-1"],
                action="create",
                target_path="e2e/specs/c1.spec.yaml",
                summary="Case 1",
                required=True,
                kind="web_ui",
            )
        ],
    )
    snap = build_acceptance_snapshot({"web-app": "a" * 40}, e2e_plan, revision=1)

    with pytest.raises(ValidationError, match="dispatched snapshot"):
        E2eRunConfig(
            requirement_id="req_1",
            repo_id="web-app",
            repo_path=tmp_path,
            worktree_path=tmp_path,
            output_dir=tmp_path,
            purpose="acceptance",
            base_url="http://localhost:5173",
            snapshot=None,
            required_case_ids=["CASE-1"],
        )

    with pytest.raises(ValidationError, match="non-empty required_case_ids"):
        E2eRunConfig(
            requirement_id="req_1",
            repo_id="web-app",
            repo_path=tmp_path,
            worktree_path=tmp_path,
            output_dir=tmp_path,
            purpose="acceptance",
            base_url="http://localhost:5173",
            snapshot=snap,
            required_case_ids=[],
        )

    # Diagnostic runs may omit snapshot and required_case_ids
    diag = E2eRunConfig(
        requirement_id="req_1",
        repo_id="web-app",
        repo_path=tmp_path,
        worktree_path=tmp_path,
        output_dir=tmp_path,
        purpose="diagnostic",
        base_url="http://localhost:5173",
    )
    assert diag.purpose == "diagnostic"


@pytest.mark.asyncio
async def test_api_run_e2e_sync_artifacts_traversal_and_failure_feedback(tmp_path: Path) -> None:
    """Test POST /e2e/run, GET /artifacts (with traversal blocks), and POST /feedback on single-repo requirement."""
    store, ctrl, app, repo_path, sha = _setup_single_repo_env(tmp_path)
    plan = store.get("req_2d_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    build_acceptance_snapshot({"web-app": sha}, plan.e2e_test_plan, revision=1)

    # 1. Run a failing formal acceptance run via API that writes a failure screenshot
    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        """
import json, os, pathlib, sys
from datetime import datetime, timedelta, timezone
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
(out / "cases" / "req-2d-ui").mkdir(parents=True, exist_ok=True)
(out / "cases" / "req-2d-ui" / "fail.png").write_bytes(b"\\x89PNG\\r\\n\\x1a\\nfake-png")
(out / "report.html").write_text("<html><body>E2E Report</body></html>", encoding="utf-8")
t0 = datetime.now(timezone.utc) - timedelta(seconds=2)
manifest = json.loads(pathlib.Path(sys.argv[sys.argv.index("--manifest") + 1]).read_text(encoding="utf-8"))
report = {
    "schema_version": "1.0",
    "e2e_run_id": os.environ["E2E_RUN_ID"],
    "requirement_id": os.environ["E2E_REQUIREMENT_ID"],
    "repo_id": manifest["repo_id"],
    "scope": "req",
    "base_url": os.environ["E2E_BASE_URL"],
    "snapshot": manifest["snapshot"],
    "counts": {"total": 1, "passed": 0, "failed": 1, "skipped": 0, "error": 0},
    "duration_ms": 120,
    "execution_status": "completed",
    "planned_case_count": 1,
    "started_at": t0.isoformat(),
    "finished_at": (t0 + timedelta(seconds=1)).isoformat(),
    "cases": [{
        "case_id": "REQ-2D-UI",
        "slug": "req-2d-ui",
        "name": "Verify checkout UI",
        "status": "failed",
        "duration_ms": 120,
        "error_summary": "Button disabled",
        "screenshot_path": "cases/req-2d-ui/fail.png",
        "failed_requests": [{"method": "POST", "url": "/api/checkout", "status": 500, "trace_id": "tr-1"}],
        "attempts": [{"attempt": 1, "status": "failed", "duration_ms": 120, "error_summary": "Button disabled"}],
    }],
}
(out / "summary.json").write_text(json.dumps(report), encoding="utf-8")
sys.exit(1)
""",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            "/api/requirements/req_2d_1/e2e/run",
            json={
                "purpose": "acceptance",
                "scope": "req",
                "base_url": "http://127.0.0.1:5173",
                "environment_confirmed": True,
                "sync": True,
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        fail_run_id = body["e2e_run_id"]
        assert body["run"]["status"] == "failed"
        assert body["status"]["e2e_acceptance"]["status"] == "failed"
        assert body["status"]["status"] == "blocked"

        # Verify isolated worktree was cleaned up
        wt_dir = store.root / "e2e_worktrees" / "req_2d_1" / fail_run_id
        assert not wt_dir.exists()

        # 2. Artifact serving: valid PNG & HTML work; traversal & internal files blocked
        png_resp = await client.get(
            f"/api/requirements/req_2d_1/e2e/runs/{fail_run_id}/artifacts/cases/req-2d-ui/fail.png"
        )
        assert png_resp.status_code == 200
        assert png_resp.headers["content-type"].startswith("image/png")
        assert png_resp.headers["x-content-type-options"] == "nosniff"
        assert png_resp.content.startswith(b"\x89PNG")

        html_resp = await client.get(
            f"/api/requirements/req_2d_1/e2e/runs/{fail_run_id}/artifacts/report.html"
        )
        assert html_resp.status_code == 200
        assert "E2E Report" in html_resp.text

        # Block path traversal and internal runner.lock
        trav_resp = await client.get(
            f"/api/requirements/req_2d_1/e2e/runs/{fail_run_id}/artifacts/../../requirements.sqlite3"
        )
        assert trav_resp.status_code in (404, 422)

        lock_resp = await client.get(
            f"/api/requirements/req_2d_1/e2e/runs/{fail_run_id}/artifacts/runner.lock"
        )
        assert lock_resp.status_code == 422

        # 3. Failure-to-feedback loop works on single-repo requirement!
        ctrl._run_integration_triage = AsyncMock(  # type: ignore[method-assign]
            return_value=IntegrationTriagePayload(
                root_cause_summary="Checkout API returned 500",
                classification="single_repo",
                affected_repos=["web-app"],
                fix_plans=[],
                recommended_next_step="Fix checkout handler",
            )
        )
        fb_resp = await client.post(
            f"/api/requirements/req_2d_1/e2e/runs/{fail_run_id}/feedback",
            json={"note": "Reproduced on local staging"},
        )
        assert fb_resp.status_code == 200, fb_resp.text
        updated_run, _ = store.get_e2e_run("req_2d_1", fail_run_id)
        assert updated_run.feedback_id is not None
        assert updated_run.status == "failed"

        # 4. Now run a passing formal acceptance run via API -> status becomes accepted
        _write_fake_af_e2e(
            repo_path / "node_modules" / ".bin",
            """
import json, os, pathlib, sys
from datetime import datetime, timedelta, timezone
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
t0 = datetime.now(timezone.utc) - timedelta(seconds=2)
manifest = json.loads(pathlib.Path(sys.argv[sys.argv.index("--manifest") + 1]).read_text(encoding="utf-8"))
report = {
    "schema_version": "1.0",
    "e2e_run_id": os.environ["E2E_RUN_ID"],
    "requirement_id": os.environ["E2E_REQUIREMENT_ID"],
    "repo_id": manifest["repo_id"],
    "scope": "req",
    "base_url": os.environ["E2E_BASE_URL"],
    "snapshot": manifest["snapshot"],
    "counts": {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "error": 0},
    "duration_ms": 95,
    "execution_status": "completed",
    "planned_case_count": 1,
    "started_at": t0.isoformat(),
    "finished_at": (t0 + timedelta(seconds=1)).isoformat(),
    "cases": [{
        "case_id": "REQ-2D-UI",
        "slug": "req-2d-ui",
        "name": "Verify checkout UI",
        "status": "passed",
        "duration_ms": 95,
        "attempts": [{"attempt": 1, "status": "passed", "duration_ms": 95}],
    }],
}
(out / "summary.json").write_text(json.dumps(report), encoding="utf-8")
""",
        )
        pass_resp = await client.post(
            "/api/requirements/req_2d_1/e2e/run",
            json={
                "purpose": "acceptance",
                "scope": "req",
                "base_url": "http://127.0.0.1:5173",
                "environment_confirmed": True,
                "sync": True,
            },
        )
        assert pass_resp.status_code == 200, pass_resp.text
        pass_body = pass_resp.json()
        assert pass_body["run"]["status"] == "passed"
        assert pass_body["status"]["e2e_acceptance"]["status"] == "passed"
        assert pass_body["status"]["status"] == "accepted"


@pytest.mark.asyncio
async def test_api_run_e2e_async_cancel_and_app_lifespan_recovery(tmp_path: Path) -> None:
    """Test async POST /e2e/run + POST /cancel and FastAPI lifespan startup recovery."""
    store, _, app, repo_path, _ = _setup_single_repo_env(tmp_path)
    started_marker = tmp_path / "async_started.txt"
    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import pathlib, time
pathlib.Path({str(started_marker)!r}).write_text("1", encoding="utf-8")
time.sleep(30)
""",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        start_resp = await client.post(
            "/api/requirements/req_2d_1/e2e/run",
            json={
                "purpose": "diagnostic",
                "scope": "req",
                "base_url": "http://127.0.0.1:5173",
                "sync": False,
            },
        )
        assert start_resp.status_code == 200
        run_id = start_resp.json()["e2e_run_id"]

        for _ in range(50):
            if started_marker.is_file():
                break
            await asyncio.sleep(0.05)
        assert started_marker.is_file()

        cancel_resp = await client.post(
            f"/api/requirements/req_2d_1/e2e/runs/{run_id}/cancel"
        )
        assert cancel_resp.status_code == 200
        saved, _ = store.get_e2e_run("req_2d_1", run_id)
        assert saved.status == "canceled"

    # Lifespan startup recovery test: seed an orphaned running run and boot create_app lifespan
    t0 = datetime.now(timezone.utc) - timedelta(seconds=10)
    orphan_dir = store.root / "e2e_runs" / "req_2d_1" / "e2e_boot_orphan"
    orphan_dir.mkdir(parents=True)
    store.create_e2e_run(
        E2eRunSummary(
            e2e_run_id="e2e_boot_orphan",
            sequence=10,
            requirement_id="req_2d_1",
            repo_id="web-app",
            status="running",
            report_dir=str(orphan_dir),
            started_at=t0,
        )
    )
    full_app = create_app(SimpleNamespace(), session_token="tok-boot", requirement_store=store)  # type: ignore[arg-type]
    async with full_app.router.lifespan_context(full_app):
        recovered, _ = store.get_e2e_run("req_2d_1", "e2e_boot_orphan")
        assert recovered.status == "interrupted"


def test_repo_prd_and_stage_prompts_include_e2e_asset_maintenance(tmp_path: Path) -> None:
    """Verify target repo PRD renders E2E test assets checklist and Stage 2/3 prompts include auto-maintenance rules."""
    store, _, _, _, _ = _setup_single_repo_env(tmp_path)
    record = store.get("req_2d_1")
    assert record.plan is not None
    repo_prd = render_repo_prd(record, record.plan, "web-app")
    assert "## 4. E2E 测试资产维护清单" in repo_prd
    assert "REQ-2D-UI" in repo_prd
    assert "e2e/specs/req2d.spec.yaml" in repo_prd

    p_dag = build_plan_dag_prompt(repo_prd, ["AC-1"], False)
    assert "E2E 测试资产维护清单" in p_dag.render()

    p_code = build_task_coding_prompt("task: TASK-001", repo_prd)
    assert "e2e/specs/*.spec.yaml" in p_code.render()

    p_rev = build_code_review_prompt("diff --git a/x b/x", repo_prd, "standard")
    assert "E2E 测试资产维护清单" in p_rev.render()


@pytest.mark.asyncio
async def test_review_fixes_csp_symlink_managed_idempotency_and_single_repo_projection(
    tmp_path: Path,
) -> None:
    """Regression coverage for Code Review P0/P1 fixes:
    - HTML/SVG CSP sandbox headers (no allow-same-origin) + Range FileResponse
    - Symlink escape & traversal blocked by resolve_e2e_artifact_path
    - managed mode dev_server_command array validation and empty rejection (422)
    - Async run_e2e(sync=False) immediately persists queued run & 404 on unknown cancel
    - Duplicate POST /feedback idempotency & single-repo cross_repo_integration projection
    """
    store, ctrl, app, repo_path, _sha = _setup_single_repo_env(tmp_path)

    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        """
import json, os, pathlib, sys
from datetime import datetime, timedelta, timezone
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
(out / "cases" / "req-2d-ui").mkdir(parents=True, exist_ok=True)
(out / "cases" / "req-2d-ui" / "fail.png").write_bytes(b"\\x89PNG\\r\\n\\x1a\\nfake-png")
(out / "cases" / "req-2d-ui" / "bad.svg").write_text("<svg onload=alert(1)/>", encoding="utf-8")
(out / "report.html").write_text("<html><script>fetch('/')</script></html>", encoding="utf-8")
t0 = datetime.now(timezone.utc) - timedelta(seconds=2)
manifest = json.loads(pathlib.Path(sys.argv[sys.argv.index("--manifest") + 1]).read_text(encoding="utf-8"))
report = {
    "schema_version": "1.0",
    "e2e_run_id": os.environ["E2E_RUN_ID"],
    "requirement_id": os.environ["E2E_REQUIREMENT_ID"],
    "repo_id": manifest["repo_id"],
    "scope": "req",
    "base_url": os.environ["E2E_BASE_URL"],
    "snapshot": manifest["snapshot"],
    "counts": {"total": 1, "passed": 0, "failed": 1, "skipped": 0, "error": 0},
    "duration_ms": 80,
    "execution_status": "completed",
    "planned_case_count": 1,
    "started_at": t0.isoformat(),
    "finished_at": (t0 + timedelta(seconds=1)).isoformat(),
    "cases": [{
        "case_id": "REQ-2D-UI",
        "slug": "req-2d-ui",
        "name": "Verify checkout UI",
        "status": "failed",
        "duration_ms": 80,
        "error_summary": "Failed assertion",
        "screenshot_path": "cases/req-2d-ui/bad.svg",
        "attempts": [{"attempt": 1, "status": "failed", "duration_ms": 80, "error_summary": "Failed assertion"}],
    }],
}
(out / "summary.json").write_text(json.dumps(report), encoding="utf-8")
sys.exit(1)
""",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. managed mode without dev_server_command fails fast with 422
        bad_managed = await client.post(
            "/api/requirements/req_2d_1/e2e/run",
            json={
                "purpose": "diagnostic",
                "base_url": "http://127.0.0.1:5173",
                "frontend_service_mode": "managed",
            },
        )
        assert bad_managed.status_code == 422

        # 2. Cancel nonexistent run returns 404
        bad_cancel = await client.post(
            "/api/requirements/req_2d_1/e2e/runs/e2e_nonexistent/cancel"
        )
        assert bad_cancel.status_code == 404

        # 3. Run sync failing run to inspect CSP, symlink escape, and single-repo feedback
        resp = await client.post(
            "/api/requirements/req_2d_1/e2e/run",
            json={
                "purpose": "acceptance",
                "scope": "req",
                "base_url": "http://127.0.0.1:5173",
                "environment_confirmed": True,
                "sync": True,
            },
        )
        assert resp.status_code == 200, resp.text
        run_id = resp.json()["e2e_run_id"]

        # HTML artifact has strict CSP sandbox WITHOUT allow-same-origin
        html_resp = await client.get(
            f"/api/requirements/req_2d_1/e2e/runs/{run_id}/artifacts/report.html"
        )
        assert html_resp.status_code == 200
        csp = html_resp.headers.get("content-security-policy", "")
        assert "sandbox allow-scripts" in csp
        assert "allow-same-origin" not in csp

        # SVG artifact has sandbox default-src 'none' + attachment disposition
        svg_resp = await client.get(
            f"/api/requirements/req_2d_1/e2e/runs/{run_id}/artifacts/cases/req-2d-ui/bad.svg"
        )
        assert svg_resp.status_code == 200
        assert "default-src 'none'" in svg_resp.headers.get("content-security-policy", "")
        assert "attachment" in svg_resp.headers.get("content-disposition", "")

        # Symlink escape inside report_dir is rejected
        summary, _ = store.get_e2e_run("req_2d_1", run_id)
        secret_outside = tmp_path / "outside-secret.txt"
        secret_outside.write_text("TOP_SECRET", encoding="utf-8")
        symlink_path = Path(summary.report_dir) / "escape.txt"
        symlink_path.symlink_to(secret_outside)
        with pytest.raises(ValueError, match="escapes"):
            ctrl.resolve_e2e_artifact_path("req_2d_1", run_id, "escape.txt")
        with pytest.raises(ValueError, match="escapes"):
            ctrl.resolve_e2e_artifact_path("req_2d_1", run_id, "../outside-secret.txt")

        # 4. Feedback submission on single-repo: skips unsupported .svg screenshot safely,
        # projects cross_repo_integration.status == "issue_open", and is idempotent on retry
        triage_mock = AsyncMock(
            return_value=IntegrationTriagePayload(
                root_cause_summary="Single-repo UI defect",
                classification="single_repo",
                affected_repos=["web-app"],
                fix_plans=[],
                recommended_next_step="Fix web-app button state",
            )
        )
        ctrl._run_integration_triage = triage_mock  # type: ignore[method-assign]

        fb1 = await client.post(
            f"/api/requirements/req_2d_1/e2e/runs/{run_id}/feedback",
            json={"note": "First submit"},
        )
        assert fb1.status_code == 200, fb1.text
        fb1_body = fb1.json()
        assert fb1_body["cross_repo_integration"]["required"] is False
        assert fb1_body["cross_repo_integration"]["status"] == "issue_open"
        assert len(fb1_body["cross_repo_integration"]["feedbacks"]) == 1
        assert triage_mock.await_count == 1

        # Second submit is idempotent (no second triage, no duplicate feedback)
        fb2 = await client.post(
            f"/api/requirements/req_2d_1/e2e/runs/{run_id}/feedback",
            json={"note": "Duplicate submit"},
        )
        assert fb2.status_code == 200
        assert len(fb2.json()["cross_repo_integration"]["feedbacks"]) == 1
        assert triage_mock.await_count == 1

        # 5. Async run_e2e(sync=False) immediately exposes queued run in response & overview
        async_resp = await client.post(
            "/api/requirements/req_2d_1/e2e/run",
            json={
                "purpose": "diagnostic",
                "scope": "req",
                "base_url": "http://127.0.0.1:5173",
                "sync": False,
            },
        )
        assert async_resp.status_code == 200, async_resp.text
        async_body = async_resp.json()
        assert async_body["run"] is not None
        assert async_body["run"]["status"] == "queued"
        task = ctrl._e2e_tasks.get(("req_2d_1", async_body["e2e_run_id"]))
        if task is not None:
            await asyncio.wait_for(task, timeout=10.0)
