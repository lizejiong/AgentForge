"""Unit and API integration tests for Batch 2B requirement E2E gate, SQLite store, and endpoints."""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agentforge.e2e.models import (
    E2eCaseAttempt,
    E2eCaseResult,
    E2eCounts,
    E2ePlannedCase,
    E2eReportSummaryV1,
    E2eTestPlan,
)
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.models import (
    AcceptanceItem,
    BusinessProject,
    Candidate,
    DeliveryPlan,
    PlannedRepository,
    Repository,
    RequirementItem,
    RequirementRecord,
)
from agentforge.requirements.plan import verify_plan_structure
from agentforge.requirements.prd import render_enterprise_prd
from agentforge.requirements.store import RequirementStore
from agentforge.server.app import create_app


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


class _FakeWorkflow:
    def __init__(self) -> None:
        self.config = None

    def resolve_adapters(self):
        return {}


def _init_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=path, check=True)
    (path / "README.md").write_text("# app\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=path, check=True, capture_output=True, text=True
    )
    return res.stdout.strip()


def _sample_plan(*, e2e_enabled: bool = True, target_repo_id: str = "web-app") -> DeliveryPlan:
    e2e_plan = (
        E2eTestPlan(
            enabled=True,
            target_repo_id=target_repo_id,
            regression_tags=["@smoke"],
            cases=[
                E2ePlannedCase(
                    case_id="REQ-1-UI",
                    ac_ids=["AC-1"],
                    action="create",
                    target_path="e2e/specs/req1-ui.spec.yaml",
                    summary="Verify login and dashboard flow",
                    required=True,
                    kind="web_ui",
                ),
            ],
        )
        if e2e_enabled
        else None
    )
    return DeliveryPlan(
        goal="Support user login and dashboard",
        repositories=[
            PlannedRepository(repo_id="web-app", role="write", scope="UI login flow"),
        ],
        requirements=[
            RequirementItem(
                id="REQ-1",
                title="User login",
                description="Users can log in and see dashboard",
                repo_ids=["web-app"],
            )
        ],
        acceptance=[
            AcceptanceItem(
                id="AC-1",
                description="Login succeeds",
                req_ids=["REQ-1"],
                repo_ids=["web-app"],
                scope="repository",
                required=True,
            )
        ],
        e2e_test_plan=e2e_plan,
    )


def _sample_report(
    *,
    run_id: str,
    passed: bool = True,
    execution_status: str = "completed",
    planned_case_count: int = 1,
) -> E2eReportSummaryV1:
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    case_status = "passed" if passed else "failed"
    return E2eReportSummaryV1(
        e2e_run_id=run_id,
        requirement_id="req_e2e_1",
        scope="req",
        base_url="http://localhost:3000",
        counts=E2eCounts(
            total=1,
            passed=1 if passed else 0,
            failed=0 if passed else 1,
            skipped=0,
            error=0,
        ),
        duration_ms=1200,
        execution_status=execution_status,  # type: ignore[arg-type]
        planned_case_count=planned_case_count,
        started_at=t0,
        finished_at=t0 + timedelta(seconds=2),
        cases=[
            E2eCaseResult(
                case_id="REQ-1-UI",
                slug="req-1-ui",
                name="Verify login",
                status=case_status,  # type: ignore[arg-type]
                duration_ms=1200,
                attempts=[
                    E2eCaseAttempt(
                        attempt=1,
                        status=case_status,  # type: ignore[arg-type]
                        duration_ms=1200,
                        trace_id="af-trace-1",
                    )
                ],
                trace_id="af-trace-1",
                video_path="videos/req-1-ui.webm",
            )
        ],
    )


def test_delivery_plan_e2e_validation_and_prd_rendering(tmp_path: Path) -> None:
    repo_dir = tmp_path / "web-app"
    sha = _init_git_repo(repo_dir)
    record = RequirementRecord(
        requirement_id="req_1",
        project_id="proj",
        title="Login",
        created_at="2026-12-16T10:00:00+00:00",
        candidates=[
            Candidate(
                repo_id="web-app",
                base_ref="HEAD",
                base_commit_sha=sha,
                path=repo_dir,
                role="write",
            )
        ],
        sources=[],
    )
    valid_plan = _sample_plan(e2e_enabled=True, target_repo_id="web-app")
    verify_plan_structure(record, valid_plan)
    prd = render_enterprise_prd(record, valid_plan)
    assert "## 8. E2E 验收计划" in prd
    assert "REQ-1-UI" in prd

    bad_repo_plan = _sample_plan(e2e_enabled=True, target_repo_id="unknown-repo")
    with pytest.raises(ValueError, match="target_repo_id"):
        verify_plan_structure(record, bad_repo_plan)


@pytest.mark.asyncio
async def test_batch2b_e2e_gate_store_delivery_block_waiver_and_api(tmp_path: Path) -> None:
    repo_dir = tmp_path / "web-app"
    base_sha = _init_git_repo(repo_dir)
    verified_sha = "deadbeef" * 5

    store = RequirementStore(tmp_path / "hub")
    store.save_project(
        BusinessProject(
            project_id="proj",
            name="Test Project",
            repositories=[Repository(repo_id="web-app", path=repo_dir)],
        )
    )

    plan = _sample_plan(e2e_enabled=True)
    rec = RequirementRecord(
        requirement_id="req_e2e_1",
        project_id="proj",
        title="Login Flow",
        created_at="2026-12-16T10:00:00+00:00",
        approved_at="2026-12-16T10:01:00+00:00",
        candidates=[
            Candidate(
                repo_id="web-app",
                base_ref="main",
                base_commit_sha=base_sha,
                path=repo_dir,
                role="write",
            )
        ],
        sources=[],
        plan=plan,
        run_ids={"web-app": "run_web_1"},
    )
    store.create(rec)

    repo_status = SimpleNamespace(
        run_id="run_web_1",
        status="COMPLETED",
        current_stage="stage3",
        current_step="S3-Audit",
        integration_branch="af/req-e2e-1",
        verified_commit_sha=verified_sha,
        report_valid=True,
        pause_context={},
        report_validity_detail=None,
    )
    fake_ctrl = _FakeRepoController(
        {"run_web_1": repo_status},
        {
            "run_web_1": object()
        },
    )

    controller = RequirementController(_FakeWorkflow(), store=store)  # type: ignore[arg-type]
    controller._controllers[repo_dir.resolve()] = fake_ctrl  # type: ignore[assignment]

    app = create_app(_FakeWorkflow(), session_token="tok-2b", requirement_store=store)  # type: ignore[arg-type]
    # Inject our pre-configured RequirementController into app routes via a fresh router?
    # Better: patch controller._controllers on the app's RequirementController or test both controller & API!
    app_ctrl = RequirementController(_FakeWorkflow(), store=store)  # type: ignore[arg-type]
    app_ctrl._controllers[repo_dir.resolve()] = fake_ctrl  # type: ignore[assignment]
    from fastapi import FastAPI

    from agentforge.server.requirements import build_requirement_router

    test_app = FastAPI()
    test_app.include_router(build_requirement_router(app_ctrl))
    _ = app  # keep import exercised

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as api:
        # 1. Repo is COMPLETED, but E2E is pending -> requirement is in "integration", delivery blocked!
        st1 = (await api.get("/api/requirements/req_e2e_1")).json()
        assert st1["status"] == "integration"
        assert st1["e2e_acceptance"]["status"] == "pending"

        with pytest.raises(ValueError, match="E2E 验收门禁"):
            app_ctrl.merge_repository("req_e2e_1", "web-app")

        # 2. Diagnostic failing run must NOT alter formal E2E state ("pending")
        diag_res = await api.post(
            "/api/requirements/req_e2e_1/e2e/import",
            json={
                "report": _sample_report(run_id="e2e-diag-1", passed=False).model_dump(mode="json"),
                "purpose": "diagnostic",
            },
        )
        assert diag_res.status_code == 200
        assert diag_res.json()["e2e_acceptance"]["status"] == "pending"
        assert diag_res.json()["status"] == "integration"

        # 3. Formal failing run moves requirement to "blocked"
        fail_res = await api.post(
            "/api/requirements/req_e2e_1/e2e/import",
            json={
                "report": _sample_report(run_id="e2e-acc-1", passed=False).model_dump(mode="json"),
                "purpose": "acceptance",
            },
        )
        assert fail_res.status_code == 200
        assert fail_res.json()["e2e_acceptance"]["status"] == "failed"
        assert fail_res.json()["status"] == "blocked"

        # 4. Controlled waiver moves E2E to "waived" and requirement to "accepted"
        waive_res = await api.post(
            "/api/requirements/req_e2e_1/e2e/waive",
            json={"reason": "Staging third-party sandbox down; verified manually"},
        )
        assert waive_res.status_code == 200
        assert waive_res.json()["e2e_acceptance"]["status"] == "waived"
        assert waive_res.json()["status"] == "accepted"
        waiver_id = waive_res.json()["e2e_acceptance"]["waiver"]["waiver_id"]

        # 5. Revoking waiver falls back to "failed" -> "blocked"
        rev_res = await api.post(f"/api/requirements/req_e2e_1/e2e/waivers/{waiver_id}/revoke")
        assert rev_res.status_code == 200
        assert rev_res.json()["e2e_acceptance"]["status"] == "failed"
        assert rev_res.json()["status"] == "blocked"

        # 6. Bumping snapshot revision invalidates prior run -> "stale" -> "retest"
        bump_res = await api.post("/api/requirements/req_e2e_1/e2e/snapshot/bump")
        assert bump_res.status_code == 200
        assert bump_res.json()["e2e_acceptance"]["status"] == "stale"
        assert bump_res.json()["status"] == "retest"

        # 7. Importing passing formal run under current snapshot -> "passed" -> "accepted"
        pass_res = await api.post(
            "/api/requirements/req_e2e_1/e2e/import",
            json={
                "report": _sample_report(run_id="e2e-acc-2", passed=True).model_dump(mode="json"),
                "purpose": "acceptance",
            },
        )
        assert pass_res.status_code == 200
        assert pass_res.json()["e2e_acceptance"]["status"] == "passed"
        assert pass_res.json()["status"] == "accepted"

        # 8. Overview & detail endpoints return monotonic sequences and artifacts
        ov = (await api.get("/api/requirements/req_e2e_1/e2e")).json()
        assert [r["sequence"] for r in ov["runs"]] == [1, 2, 3]
        detail = (await api.get("/api/requirements/req_e2e_1/e2e/runs/e2e-acc-2")).json()
        assert detail["summary"]["sequence"] == 3
        assert detail["detail"]["cases"][0]["video_path"] == "videos/req-1-ui.webm"

        # 9. Summary list includes e2e_status
        summaries = (await api.get("/api/requirements")).json()["requirements"]
        assert summaries[0]["e2e_status"] == "passed"
