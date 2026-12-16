"""Unit and API integration tests for Batch 2B requirement E2E gate, SQLite store, and B01-B17 boundary regressions."""

from __future__ import annotations

import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from agentforge.e2e.models import (
    E2eAcceptanceSnapshot,
    E2eCaseAttempt,
    E2eCaseResult,
    E2eCounts,
    E2ePlannedCase,
    E2eReportSummaryV1,
    E2eRunSummary,
    E2eTestPlan,
    E2eWaiverRecord,
)
from agentforge.e2e.snapshot import build_acceptance_snapshot
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.models import (
    AcceptanceItem,
    BusinessProject,
    Candidate,
    DeliveryPlan,
    IntegrationFeedbackRecord,
    IntegrationTriagePayload,
    PlannedRepository,
    Repository,
    RequirementItem,
    RequirementRecord,
)
from agentforge.requirements.plan import verify_plan_structure
from agentforge.requirements.prd import render_enterprise_prd
from agentforge.requirements.store import RequirementStore
from agentforge.server.app import create_app
from agentforge.server.requirements import build_requirement_router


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

    async def reverify_run(self, run_id: str, *, background: bool = True) -> SimpleNamespace:
        return SimpleNamespace(ok=True, message="reverify started")


class _FakeWorkflow:
    def __init__(self) -> None:
        self.config = None

    def resolve_adapters(self):
        return {}


def _init_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=path, check=True)
    (path / "README.md").write_text("# app\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=path, check=True, capture_output=True, text=True
    )
    return res.stdout.strip()


def _sample_plan(*, e2e_enabled: bool = True, target_repo_id: str | None = "web-app") -> DeliveryPlan:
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
        else E2eTestPlan(enabled=False, target_repo_id=None, cases=[])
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
    requirement_id: str = "req_e2e_1",
    repo_id: str | None = "web-app",
    snapshot: E2eAcceptanceSnapshot | None = None,
    passed: bool = True,
    execution_status: str = "completed",
    planned_case_count: int = 1,
    scope: str = "req",
    base_url: str = "http://localhost:3000",
) -> E2eReportSummaryV1:
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    case_status = "passed" if passed else "failed"
    return E2eReportSummaryV1(
        e2e_run_id=run_id,
        requirement_id=requirement_id,
        repo_id=repo_id,
        scope=scope,  # type: ignore[arg-type]
        base_url=base_url,
        snapshot=snapshot,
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


def _setup_controller(
    tmp_path: Path,
    *,
    requirement_id: str = "req_e2e_1",
    e2e_enabled: bool = True,
    approved: bool = True,
    repo_completed: bool = True,
) -> tuple[RequirementStore, RequirementController, FastAPI, Path, str]:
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
    plan = _sample_plan(e2e_enabled=e2e_enabled)
    rec = RequirementRecord(
        requirement_id=requirement_id,
        project_id="proj",
        title="Login Flow",
        created_at="2026-12-16T10:00:00+00:00",
        approved_at="2026-12-16T10:01:00+00:00" if approved else None,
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
        run_ids={"web-app": "run_web_1"} if approved else {},
    )
    store.create(rec)

    repo_status = SimpleNamespace(
        run_id="run_web_1",
        status="COMPLETED" if repo_completed else "RUNNING",
        current_stage="stage3",
        current_step="S3-Audit",
        integration_branch="af/req-e2e-1",
        verified_commit_sha=verified_sha if repo_completed else None,
        report_valid=True if repo_completed else None,
        pause_context={},
        report_validity_detail=None,
    )
    fake_ctrl = _FakeRepoController({"run_web_1": repo_status}, {"run_web_1": object()})

    controller = RequirementController(_FakeWorkflow(), store=store)  # type: ignore[arg-type]
    controller._controllers[repo_dir.resolve()] = fake_ctrl  # type: ignore[assignment]

    test_app = FastAPI()
    test_app.include_router(build_requirement_router(controller))
    _ = create_app(_FakeWorkflow(), session_token="tok-2b", requirement_store=store)  # type: ignore[arg-type]
    return store, controller, test_app, repo_dir, verified_sha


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
async def test_batch2b_e2e_gate_store_delivery_compat_waiver_and_api(tmp_path: Path) -> None:
    _, controller, test_app, _, verified_sha = _setup_controller(tmp_path)
    plan = controller.store.get("req_e2e_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap_r1 = build_acceptance_snapshot({"web-app": verified_sha}, plan.e2e_test_plan, revision=1)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as api:
        # 1. B09: Repo is COMPLETED, E2E is pending -> requirement is in "integration",
        #    and _ready_delivery_target does NOT block per-repo delivery (deploy-first, E2E-afterwards).
        st1 = (await api.get("/api/requirements/req_e2e_1")).json()
        assert st1["status"] == "integration"
        assert st1["e2e_acceptance"]["status"] == "pending"
        _, _, src_branch, _, _ = controller._ready_delivery_target("req_e2e_1", "web-app")
        assert src_branch == "af/req-e2e-1"

        # 2. B16: Diagnostic failing run must NOT alter formal E2E state ("pending")
        diag_res = await api.post(
            "/api/requirements/req_e2e_1/e2e/import",
            json={
                "report": _sample_report(
                    run_id="e2e-diag-1", snapshot=snap_r1, passed=False
                ).model_dump(mode="json"),
                "purpose": "diagnostic",
                "environment_confirmed": True,
            },
        )
        assert diag_res.status_code == 200
        assert diag_res.json()["e2e_acceptance"]["status"] == "pending"
        assert diag_res.json()["status"] == "integration"

        # 3. B14: Formal failing run moves requirement to "blocked", but in-repo stage3 stays COMPLETED
        fail_res = await api.post(
            "/api/requirements/req_e2e_1/e2e/import",
            json={
                "report": _sample_report(
                    run_id="e2e-acc-1", snapshot=snap_r1, passed=False
                ).model_dump(mode="json"),
                "purpose": "acceptance",
                "environment_confirmed": True,
            },
        )
        assert fail_res.status_code == 200
        assert fail_res.json()["e2e_acceptance"]["status"] == "failed"
        assert fail_res.json()["status"] == "blocked"
        summaries_blocked = (await api.get("/api/requirements")).json()["requirements"]
        assert summaries_blocked[0]["stage_states"]["stage3"] == "COMPLETED"
        assert summaries_blocked[0]["e2e_status"] == "failed"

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

        # 7. Importing passing formal run under current r2 snapshot -> "passed" -> "accepted"
        snap_r2 = build_acceptance_snapshot(
            {"web-app": verified_sha}, plan.e2e_test_plan, revision=2
        )
        pass_res = await api.post(
            "/api/requirements/req_e2e_1/e2e/import",
            json={
                "report": _sample_report(
                    run_id="e2e-acc-2", snapshot=snap_r2, passed=True
                ).model_dump(mode="json"),
                "purpose": "acceptance",
                "environment_confirmed": True,
            },
        )
        assert pass_res.status_code == 200
        assert pass_res.json()["e2e_acceptance"]["status"] == "passed"
        assert pass_res.json()["status"] == "accepted"

        # 8. Overview & detail endpoints return monotonic sequences, origin=imported, and artifacts
        ov = (await api.get("/api/requirements/req_e2e_1/e2e")).json()
        assert [r["sequence"] for r in ov["runs"]] == [1, 2, 3]
        assert all(r["origin"] == "imported" for r in ov["runs"])
        detail = (await api.get("/api/requirements/req_e2e_1/e2e/runs/e2e-acc-2")).json()
        assert detail["summary"]["sequence"] == 3
        assert detail["detail"]["cases"][0]["video_path"] == "videos/req-1-ui.webm"


@pytest.mark.asyncio
async def test_b01_to_b04_identity_preservation_and_api_lockdown(tmp_path: Path) -> None:
    """B01-B04: Preserve report.snapshot & report.repo_id, default environment_confirmed=False, forbid API overrides."""
    _, controller, test_app, _, verified_sha = _setup_controller(tmp_path)
    plan = controller.store.get("req_e2e_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap_r1 = build_acceptance_snapshot({"web-app": verified_sha}, plan.e2e_test_plan, revision=1)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as api:
        # B01: Report with snapshot=None preserves snapshot=None and cannot satisfy gate
        res_no_snap = await api.post(
            "/api/requirements/req_e2e_1/e2e/import",
            json={
                "report": _sample_report(
                    run_id="run-no-snap", repo_id="web-app", snapshot=None, passed=True
                ).model_dump(mode="json"),
                "purpose": "acceptance",
                "environment_confirmed": True,
            },
        )
        assert res_no_snap.status_code == 200
        assert res_no_snap.json()["e2e_acceptance"]["status"] == "stale"
        assert "snapshot_changed" in res_no_snap.json()["e2e_acceptance"]["reasons"]
        assert res_no_snap.json()["e2e_acceptance"]["latest_run"]["snapshot"] is None

        # B02: Report with missing/wrong repo_id preserves original repo_id and cannot satisfy gate
        res_bad_repo = await api.post(
            "/api/requirements/req_e2e_1/e2e/import",
            json={
                "report": _sample_report(
                    run_id="run-bad-repo", repo_id="other-repo", snapshot=snap_r1, passed=True
                ).model_dump(mode="json"),
                "purpose": "acceptance",
                "environment_confirmed": True,
            },
        )
        assert res_bad_repo.status_code == 200
        assert res_bad_repo.json()["e2e_acceptance"]["status"] == "failed"
        assert "repo_id_mismatch" in res_bad_repo.json()["e2e_acceptance"]["reasons"]
        assert res_bad_repo.json()["e2e_acceptance"]["latest_run"]["repo_id"] == "other-repo"

        # B03: environment_confirmed defaults to False and blocks formal gate
        res_unconfirmed = await api.post(
            "/api/requirements/req_e2e_1/e2e/import",
            json={
                "report": _sample_report(
                    run_id="run-unconfirmed", repo_id="web-app", snapshot=snap_r1, passed=True
                ).model_dump(mode="json"),
            },
        )
        assert res_unconfirmed.status_code == 200
        assert res_unconfirmed.json()["e2e_acceptance"]["latest_run"]["environment_confirmed"] is False
        assert res_unconfirmed.json()["e2e_acceptance"]["status"] == "failed"
        assert "environment_not_confirmed" in res_unconfirmed.json()["e2e_acceptance"]["reasons"]

        # B04: API rejects client overrides of snapshot / origin / scope / base_url / repo_id
        for field, val in [
            ("snapshot", snap_r1.model_dump(mode="json")),
            ("origin", "local_run"),
            ("scope", "all"),
            ("base_url", "https://evil.example"),
            ("repo_id", "web-app"),
        ]:
            bad_res = await api.post(
                "/api/requirements/req_e2e_1/e2e/import",
                json={
                    "report": _sample_report(
                        run_id="run-override", repo_id="web-app", snapshot=snap_r1, passed=True
                    ).model_dump(mode="json"),
                    field: val,
                },
            )
            assert bad_res.status_code == 422


def test_b05_b06_idempotent_import_and_replay_conflict(tmp_path: Path) -> None:
    """B05-B06: Re-importing identical report is idempotent; same run_id with different content conflicts."""
    store, controller, _, _, verified_sha = _setup_controller(tmp_path)
    plan = store.get("req_e2e_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap_r1 = build_acceptance_snapshot({"web-app": verified_sha}, plan.e2e_test_plan, revision=1)

    failing_report = _sample_report(run_id="run-1", snapshot=snap_r1, passed=False)
    st1 = controller.import_e2e_report(
        "req_e2e_1", failing_report, purpose="acceptance", environment_confirmed=True
    )
    assert st1.e2e_acceptance.status == "failed"
    assert st1.e2e_acceptance.latest_run is not None
    assert st1.e2e_acceptance.latest_run.sequence == 1

    # B05: Exact duplicate import keeps sequence=1 and does not emit duplicate event
    st2 = controller.import_e2e_report(
        "req_e2e_1", failing_report, purpose="acceptance", environment_confirmed=True
    )
    runs = store.list_e2e_runs("req_e2e_1")
    assert len(runs) == 1
    assert runs[0].sequence == 1
    assert st2.e2e_acceptance.status == "failed"

    # B06: Replaying a passing report under the same run_id raises ValueError and never overwrites failure
    passing_same_id = _sample_report(run_id="run-1", snapshot=snap_r1, passed=True)
    with pytest.raises(ValueError, match="内容不一致"):
        controller.import_e2e_report(
            "req_e2e_1", passing_same_id, purpose="acceptance", environment_confirmed=True
        )
    assert controller.status("req_e2e_1").e2e_acceptance.status == "failed"


def test_b07_b08_cross_requirement_isolation_and_legacy_sqlite_migration(tmp_path: Path) -> None:
    """B07-B08: Composite PK isolates e2e_run_id across requirements and migrates legacy single-PK tables."""
    hub_dir = tmp_path / "hub"
    hub_dir.mkdir(parents=True, exist_ok=True)
    db_path = hub_dir / "requirements.db"

    # Create a legacy Batch 2B SQLite database with global e2e_run_id PK and no waiver unique index
    rec_a = RequirementRecord(
        requirement_id="req_a",
        project_id="proj",
        title="Req A",
        created_at="2026-12-16T10:00:00+00:00",
        approved_at="2026-12-16T10:01:00+00:00",
        candidates=[],
        sources=[],
        plan=_sample_plan(e2e_enabled=True),
    )
    rec_b = rec_a.model_copy(update={"requirement_id": "req_b", "title": "Req B"})
    snap = build_acceptance_snapshot(
        {"web-app": "a" * 40}, rec_a.plan.e2e_test_plan, revision=1  # type: ignore[arg-type]
    )
    legacy_run = E2eRunSummary(
        e2e_run_id="shared-run-id",
        sequence=1,
        requirement_id="req_a",
        repo_id="web-app",
        status="passed",
        counts=E2eCounts(total=1, passed=1),
        snapshot=snap,
        environment_confirmed=True,
        execution_complete=True,
        planned_case_count=1,
        matched_required_case_ids=["REQ-1-UI"],
        required_all_passed=True,
        started_at=datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 12, 16, 10, 1, 0, tzinfo=timezone.utc),
    )
    legacy_waiver = E2eWaiverRecord(
        requirement_id="req_a",
        waiver_id="wvr_legacy",
        reason="legacy",
        waived_at=datetime(2026, 12, 16, 10, 2, 0, tzinfo=timezone.utc),
        snapshot=snap,
    )
    with sqlite3.connect(db_path) as conn:
        conn.executescript("""
            CREATE TABLE business_projects (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE requirements (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE e2e_runs (
                e2e_run_id TEXT PRIMARY KEY,
                requirement_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                summary_json TEXT NOT NULL,
                detail_json TEXT,
                UNIQUE(requirement_id, sequence)
            );
            CREATE TABLE e2e_waivers (
                waiver_id TEXT PRIMARY KEY,
                requirement_id TEXT NOT NULL,
                payload TEXT NOT NULL
            );
        """)
        conn.execute("INSERT INTO requirements VALUES (?, ?)", ("req_a", rec_a.model_dump_json()))
        conn.execute("INSERT INTO requirements VALUES (?, ?)", ("req_b", rec_b.model_dump_json()))
        conn.execute(
            "INSERT INTO e2e_runs VALUES (?, ?, ?, ?, ?)",
            ("shared-run-id", "req_a", 1, legacy_run.model_dump_json(), None),
        )
        conn.execute(
            "INSERT INTO e2e_waivers VALUES (?, ?, ?)",
            ("wvr_legacy", "req_a", legacy_waiver.model_dump_json()),
        )

    # B08: Opening RequirementStore migrates tables losslessly
    store = RequirementStore(hub_dir)
    assert len(store.list_e2e_runs("req_a")) == 1
    assert len(store.list_e2e_waivers("req_a")) == 1

    # B07: Saving a run with the same e2e_run_id under req_b does NOT overwrite req_a
    ctrl = RequirementController(_FakeWorkflow(), store=store)  # type: ignore[arg-type]
    rep_b = _sample_report(run_id="shared-run-id", requirement_id="req_b", snapshot=snap, passed=False)
    ctrl.import_e2e_report("req_b", rep_b, purpose="acceptance", environment_confirmed=True)
    assert store.list_e2e_runs("req_a")[0].status == "passed"
    assert store.list_e2e_runs("req_b")[0].status == "failed"


def test_b10_b11_atomic_waiver_uniqueness_and_ingest_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B10-B11: Atomic active waiver uniqueness and rollback on mid-transaction failure."""
    store, controller, _, _, verified_sha = _setup_controller(tmp_path)
    plan = store.get("req_e2e_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": verified_sha}, plan.e2e_test_plan, revision=1)

    # B10: Second active waiver on same snapshot fails both at app check and DB unique index
    controller.waive_e2e("req_e2e_1", "first waiver")
    with pytest.raises(ValueError, match="有效豁免"):
        controller.waive_e2e("req_e2e_1", "second waiver")

    dup_waiver = E2eWaiverRecord(
        requirement_id="req_e2e_1",
        waiver_id="wvr_dup_db",
        reason="bypass check",
        waived_at=datetime.now(timezone.utc),
        snapshot=snap,
    )
    with pytest.raises(ValueError, match="有效豁免"):
        store.save_e2e_waiver(dup_waiver)

    # B11: Simulated failure inside E2eRunDetail creation rolls back summary + sequence
    from agentforge.requirements import store as store_mod

    orig_detail = store_mod.E2eRunDetail

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated serialization crash")

    monkeypatch.setattr(store_mod, "E2eRunDetail", _boom)
    with pytest.raises(RuntimeError, match="simulated serialization crash"):
        controller.import_e2e_report(
            "req_e2e_1",
            _sample_report(run_id="run-rollback", snapshot=snap, passed=True),
            purpose="acceptance",
            environment_confirmed=True,
        )
    monkeypatch.setattr(store_mod, "E2eRunDetail", orig_detail)
    assert store.list_e2e_runs("req_e2e_1") == []
    assert store.next_e2e_sequence("req_e2e_1") == 1


def test_b12_b15_disabled_e2e_skips_queries_and_handles_none_target_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B12, B15: Disabled E2E skips run/waiver DB queries and handles target_repo_id=None without AttributeError."""
    store, controller, _, _, _ = _setup_controller(tmp_path, e2e_enabled=False)

    def _forbid_query(*args, **kwargs):
        raise AssertionError("Should not query e2e_runs or e2e_waivers when E2E is disabled")

    monkeypatch.setattr(store, "list_e2e_runs", _forbid_query)
    monkeypatch.setattr(store, "list_e2e_waivers", _forbid_query)

    st = controller.status("req_e2e_1")
    assert st.e2e_acceptance.enabled is False
    assert st.e2e_acceptance.status == "not_applicable"
    assert st.status == "accepted"

    # B12: Diagnostic import with enabled=False and target_repo_id=None succeeds cleanly
    diag_rep = _sample_report(run_id="diag-disabled", repo_id=None, snapshot=None, passed=True)
    st_after = controller.import_e2e_report("req_e2e_1", diag_rep, purpose="diagnostic")
    assert st_after.status == "accepted"


@pytest.mark.asyncio
async def test_b13_b17_lifecycle_revision_bumps_and_unapproved_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B13, B17: reverify_repository, dispatch_integration_fix, and revise bump e2e_snapshot_revision; unapproved rejects."""
    store, controller, _, _, verified_sha = _setup_controller(tmp_path)
    plan = store.get("req_e2e_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap_r1 = build_acceptance_snapshot({"web-app": verified_sha}, plan.e2e_test_plan, revision=1)

    # Pass under r1
    controller.import_e2e_report(
        "req_e2e_1",
        _sample_report(run_id="run-r1", snapshot=snap_r1, passed=True),
        purpose="acceptance",
        environment_confirmed=True,
    )
    assert controller.status("req_e2e_1").status == "accepted"

    # B13a: reverify_repository automatically bumps e2e_snapshot_revision -> stale -> retest
    st_reverified = await controller.reverify_repository("req_e2e_1", "web-app", background=True)
    assert st_reverified.requirement.e2e_snapshot_revision == 2
    assert st_reverified.e2e_acceptance.status == "stale"
    assert st_reverified.status == "retest"

    # B13b: revise() increments e2e_snapshot_revision for v2
    revised = controller.revise("req_e2e_1")
    assert revised.e2e_snapshot_revision == 3

    # B13c: dispatch_integration_fix increments e2e_snapshot_revision
    store.update(
        "req_e2e_1",
        lambda row: row.integration_review.feedbacks.append(
            IntegrationFeedbackRecord(
                feedback_id="fb_1",
                description="Button misaligned",
                created_at="2026-12-16T10:05:00+00:00",
                versions={"web-app": verified_sha},
                status="triaged",
                triage=IntegrationTriagePayload(
                    classification="single_repo",
                    root_cause_summary="CSS issue",
                    affected_repos=["web-app"],
                    recommended_next_step="fix_repo",
                    fix_plans=[],
                ),
            )
        ),
    )
    from agentforge.requirements import _integration as integ_mod

    integ_dir = tmp_path / "integ_ws"
    integ_dir.mkdir(parents=True, exist_ok=True)
    fake_run = SimpleNamespace(run_slug="slug-1", current_cycle=1)
    fake_engine = SimpleNamespace(
        run_lock_file=lambda slug: tmp_path / "run.lock",
        event_log_path=lambda slug: tmp_path / "events.jsonl",
        git=SimpleNamespace(integration_dir=lambda slug: integ_dir, is_clean=lambda d: True),
    )
    fake_ctrl = controller._controllers[(tmp_path / "web-app").resolve()]
    fake_ctrl.store._runs["run_web_1"] = fake_run  # type: ignore[attr-defined]
    fake_ctrl._engine_for_run = lambda run: fake_engine  # type: ignore[attr-defined]
    fake_ctrl._save_feedback_images = lambda run, imgs: []  # type: ignore[attr-defined]
    fake_ctrl.store.update_run = lambda *args, **kwargs: None  # type: ignore[attr-defined]
    fake_ctrl.launch_background = lambda *args, **kwargs: None  # type: ignore[attr-defined]
    monkeypatch.setattr(
        integ_mod,
        "inspect_run_lock",
        lambda *args, **kwargs: SimpleNamespace(locked=False, owner_pid=None, possibly_stuck=False),
    )
    st_fixed = await controller.dispatch_integration_fix(
        "req_e2e_1", "fb_1", repo_ids=["web-app"], sync=False
    )
    assert st_fixed.requirement.e2e_snapshot_revision == 3

    # Verify unapproved guard (B17) on revised draft:
    with pytest.raises(ValueError, match="尚未批准方案"):
        controller.import_e2e_report(
            revised.requirement_id,
            _sample_report(run_id="run-unapproved", requirement_id=revised.requirement_id),
        )


def test_b18_b20_b26_legacy_untrusted_report_migration_and_atomic_rollback(tmp_path: Path) -> None:
    """B18, B19, B20, B26: Legacy untrusted imported reports lose formal qualification; duplicate active waivers roll back migration atomically."""
    hub_dir = tmp_path / "hub"
    hub_dir.mkdir(parents=True, exist_ok=True)
    db_path = hub_dir / "requirements.db"

    plan = _sample_plan(e2e_enabled=True)
    assert plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": "a" * 40}, plan.e2e_test_plan, revision=1)
    rec = RequirementRecord(
        requirement_id="req_legacy",
        project_id="proj",
        title="Legacy Req",
        created_at="2026-12-16T10:00:00+00:00",
        approved_at="2026-12-16T10:01:00+00:00",
        candidates=[],
        sources=[],
        plan=plan,
    )
    untrusted_summary = E2eRunSummary(
        e2e_run_id="legacy-untrusted-1",
        sequence=1,
        requirement_id="req_legacy",
        repo_id="web-app",
        purpose="acceptance",
        origin="imported",
        status="passed",
        counts=E2eCounts(total=1, passed=1),
        snapshot=snap,
        environment_confirmed=True,
        execution_complete=True,
        planned_case_count=1,
        matched_required_case_ids=["REQ-1-UI"],
        required_all_passed=True,
        import_digest=None,
        started_at=datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 12, 16, 10, 1, 0, tzinfo=timezone.utc),
    )
    from agentforge.e2e.models import E2eRunDetail

    untrusted_detail = E2eRunDetail(
        summary=untrusted_summary,
        cases=_sample_report(run_id="legacy-untrusted-1", requirement_id="req_legacy", snapshot=snap).cases,
    )
    w1 = E2eWaiverRecord(
        requirement_id="req_legacy",
        waiver_id="wvr_dup_1",
        reason="dup 1",
        waived_at=datetime(2026, 12, 16, 10, 2, 0, tzinfo=timezone.utc),
        snapshot=snap,
    )
    w2 = E2eWaiverRecord(
        requirement_id="req_legacy",
        waiver_id="wvr_dup_2",
        reason="dup 2",
        waived_at=datetime(2026, 12, 16, 10, 3, 0, tzinfo=timezone.utc),
        snapshot=snap,
    )

    with sqlite3.connect(db_path) as conn:
        conn.executescript("""
            CREATE TABLE business_projects (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE requirements (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE e2e_runs (
                e2e_run_id TEXT PRIMARY KEY,
                requirement_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                summary_json TEXT NOT NULL,
                detail_json TEXT,
                UNIQUE(requirement_id, sequence)
            );
            CREATE TABLE e2e_waivers (
                waiver_id TEXT PRIMARY KEY,
                requirement_id TEXT NOT NULL,
                payload TEXT NOT NULL
            );
        """)
        conn.execute("INSERT INTO requirements VALUES (?, ?)", ("req_legacy", rec.model_dump_json()))
        conn.execute(
            "INSERT INTO e2e_runs VALUES (?, ?, ?, ?, ?)",
            ("legacy-untrusted-1", "req_legacy", 1, untrusted_summary.model_dump_json(), untrusted_detail.model_dump_json()),
        )
        conn.execute("INSERT INTO e2e_waivers VALUES (?, ?, ?)", ("wvr_dup_1", "req_legacy", w1.model_dump_json()))
        conn.execute("INSERT INTO e2e_waivers VALUES (?, ?, ?)", ("wvr_dup_2", "req_legacy", w2.model_dump_json()))

    # B19: Duplicate active waivers fail unique index and roll back the ENTIRE migration atomically
    with pytest.raises(sqlite3.IntegrityError):
        RequirementStore(hub_dir)

    with sqlite3.connect(db_path) as conn:
        waiver_cols = {row[1] for row in conn.execute("PRAGMA table_info(e2e_waivers)").fetchall()}
        assert "snapshot_digest" not in waiver_cols
        assert "is_active" not in waiver_cols
        # Deduplicate legacy active waiver and retry
        conn.execute("DELETE FROM e2e_waivers WHERE waiver_id = ?", ("wvr_dup_2",))

    # B20: Retry succeeds, backfills snapshot_digest with zero NULLs, and repeated init is idempotent
    store = RequirementStore(hub_dir)
    RequirementStore(hub_dir)
    with sqlite3.connect(db_path) as conn:
        null_cnt = conn.execute("SELECT COUNT(*) FROM e2e_waivers WHERE snapshot_digest IS NULL").fetchone()[0]
        assert null_cnt == 0

    # B18 & B26: Historical run evidence preserved, formal qualification cancelled, detail in sync
    runs = store.list_e2e_runs("req_legacy")
    assert len(runs) == 1
    assert runs[0].status == "passed"
    assert runs[0].environment_confirmed is False
    _, detail = store.get_e2e_run("req_legacy", "legacy-untrusted-1")
    assert detail is not None
    assert detail.summary.environment_confirmed is False

    from agentforge.e2e.acceptance import check_run_acceptance_qualification

    ok, _, reasons = check_run_acceptance_qualification(
        runs[0], plan.e2e_test_plan, snap, requirement_id="req_legacy"
    )
    assert ok is False
    assert "unverified_imported_report" in reasons
    assert "environment_not_confirmed" in reasons

    ctrl = RequirementController(_FakeWorkflow(), store=store)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="历史不可信导入报告"):
        ctrl.confirm_e2e_run_environment("req_legacy", "legacy-untrusted-1")


@pytest.mark.asyncio
async def test_b21_dispatch_integration_fix_partial_failure_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B21: Pre-validation failure leaves revision untouched; mid-dispatch failure after first mutation keeps revision bumped."""
    from agentforge.requirements import _integration as integ_mod

    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    sha_a = _init_git_repo(repo_a)
    sha_b = _init_git_repo(repo_b)

    store = RequirementStore(tmp_path / "hub")
    store.save_project(
        BusinessProject(
            project_id="proj",
            name="Multi",
            repositories=[
                Repository(repo_id="repo-a", path=repo_a),
                Repository(repo_id="repo-b", path=repo_b),
            ],
        )
    )
    plan = DeliveryPlan(
        goal="Multi-repo fix",
        repositories=[
            PlannedRepository(repo_id="repo-a", role="write", scope="A"),
            PlannedRepository(repo_id="repo-b", role="write", scope="B"),
        ],
        requirements=[
            RequirementItem(id="REQ-1", title="Fix", description="Fix", repo_ids=["repo-a", "repo-b"])
        ],
        acceptance=[
            AcceptanceItem(
                id="AC-1",
                description="Works",
                req_ids=["REQ-1"],
                repo_ids=["repo-a", "repo-b"],
                scope="repository",
                required=True,
            )
        ],
        e2e_test_plan=E2eTestPlan(
            enabled=True,
            target_repo_id="repo-a",
            cases=[
                E2ePlannedCase(
                    case_id="REQ-1-E2E",
                    ac_ids=["AC-1"],
                    action="create",
                    target_path="e2e/specs/req1.spec.yaml",
                    summary="E2E",
                    required=True,
                    kind="web_ui",
                )
            ],
        ),
    )
    rec = RequirementRecord(
        requirement_id="req_multi",
        project_id="proj",
        title="Multi Fix",
        created_at="2026-12-16T10:00:00+00:00",
        approved_at="2026-12-16T10:01:00+00:00",
        candidates=[
            Candidate(repo_id="repo-a", base_ref="main", base_commit_sha=sha_a, path=repo_a, role="write"),
            Candidate(repo_id="repo-b", base_ref="main", base_commit_sha=sha_b, path=repo_b, role="write"),
        ],
        sources=[],
        plan=plan,
        run_ids={"repo-a": "run_a", "repo-b": "run_b"},
    )
    rec.integration_review.feedbacks.append(
        IntegrationFeedbackRecord(
            feedback_id="fb_multi",
            description="Broken",
            created_at="2026-12-16T10:05:00+00:00",
            versions={"repo-a": sha_a, "repo-b": sha_b},
            status="triaged",
            triage=IntegrationTriagePayload(
                classification="multi_repo",
                root_cause_summary="Broken",
                affected_repos=["repo-a", "repo-b"],
                recommended_next_step="fix_repo",
                fix_plans=[],
            ),
        )
    )
    store.create(rec)

    integ_a = tmp_path / "integ_a"
    integ_b = tmp_path / "integ_b"
    integ_a.mkdir()
    integ_b.mkdir()
    mutated: list[str] = []

    def _make_ctrl(repo_id: str, integ_dir: Path, *, fail_on_launch: bool = False) -> SimpleNamespace:
        return SimpleNamespace(
            store=SimpleNamespace(
                get_run=lambda rid: SimpleNamespace(run_slug=f"slug-{repo_id}", current_cycle=1),
                update_run=lambda rid, **kw: mutated.append(repo_id),
            ),
            _engine_for_run=lambda run: SimpleNamespace(
                run_lock_file=lambda slug: tmp_path / f"{repo_id}.lock",
                event_log_path=lambda slug: tmp_path / f"{repo_id}.events.jsonl",
                git=SimpleNamespace(
                    integration_dir=lambda slug: integ_dir,
                    is_clean=lambda d: repo_id != "repo-b",
                ),
            ),
            _save_feedback_images=lambda run, imgs: [],
            launch_background=(
                (lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("launch crash")))
                if fail_on_launch
                else (lambda *a, **kw: None)
            ),
        )

    controller = RequirementController(_FakeWorkflow(), store=store)  # type: ignore[arg-type]
    controller._controllers[repo_a.resolve()] = _make_ctrl("repo-a", integ_a)  # type: ignore[assignment]
    controller._controllers[repo_b.resolve()] = _make_ctrl("repo-b", integ_b)  # type: ignore[assignment]
    monkeypatch.setattr(
        integ_mod,
        "inspect_run_lock",
        lambda *a, **kw: SimpleNamespace(locked=False, owner_pid=None, possibly_stuck=False),
    )

    # Pre-validation failure on repo-b: neither repo mutated, revision stays 1
    with pytest.raises(ValueError, match="未提交修改"):
        await controller.dispatch_integration_fix(
            "req_multi", "fb_multi", repo_ids=["repo-a", "repo-b"], sync=False
        )
    assert mutated == []
    assert store.get("req_multi").e2e_snapshot_revision == 1

    # Now repo-b passes pre-validation, but fails during launch after repo-a is already mutated:
    # revision MUST already be bumped to 2 before the first mutation!
    controller._controllers[repo_b.resolve()] = _make_ctrl("repo-b", integ_b, fail_on_launch=True)  # type: ignore[assignment]
    controller._controllers[repo_b.resolve()].store  # type: ignore[attr-defined]
    # Make repo-b clean for pre-validation
    controller._controllers[repo_b.resolve()]._engine_for_run = lambda run: SimpleNamespace(  # type: ignore[attr-defined]
        run_lock_file=lambda slug: tmp_path / "repo-b.lock",
        event_log_path=lambda slug: tmp_path / "repo-b.events.jsonl",
        git=SimpleNamespace(integration_dir=lambda slug: integ_b, is_clean=lambda d: True),
    )
    with pytest.raises(RuntimeError, match="launch crash"):
        await controller.dispatch_integration_fix(
            "req_multi", "fb_multi", repo_ids=["repo-a", "repo-b"], sync=False
        )
    assert "repo-a" in mutated
    assert store.get("req_multi").e2e_snapshot_revision == 2


@pytest.mark.asyncio
async def test_b22_b25_b26_environment_confirmation_and_purpose_conflict(tmp_path: Path) -> None:
    """B22, B25, B26: Unconfirmed formal report can be confirmed via API or re-import without downgrade; purpose change conflicts."""
    _, controller, test_app, _, verified_sha = _setup_controller(tmp_path)
    plan = controller.store.get("req_e2e_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": verified_sha}, plan.e2e_test_plan, revision=1)
    rep = _sample_report(run_id="run-confirm-1", snapshot=snap, passed=True)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as api:
        # Import with default environment_confirmed=False
        r1 = await api.post(
            "/api/requirements/req_e2e_1/e2e/import",
            json={"report": rep.model_dump(mode="json"), "purpose": "acceptance"},
        )
        assert r1.status_code == 200
        assert r1.json()["e2e_acceptance"]["status"] == "failed"

        # B25: Re-importing same run_id with different purpose ("diagnostic") conflicts
        r_conflict = await api.post(
            "/api/requirements/req_e2e_1/e2e/import",
            json={"report": rep.model_dump(mode="json"), "purpose": "diagnostic"},
        )
        assert r_conflict.status_code == 422

        # B22 + B26: Confirm environment via dedicated endpoint -> passes, sequence stays 1, detail synced
        r_conf = await api.post("/api/requirements/req_e2e_1/e2e/runs/run-confirm-1/confirm-environment")
        assert r_conf.status_code == 200
        assert r_conf.json()["e2e_acceptance"]["status"] == "passed"
        assert r_conf.json()["status"] == "accepted"
        assert r_conf.json()["e2e_acceptance"]["latest_run"]["sequence"] == 1
        detail = (await api.get("/api/requirements/req_e2e_1/e2e/runs/run-confirm-1")).json()
        assert detail["detail"]["summary"]["environment_confirmed"] is True

        # Re-importing with default environment_confirmed=False never downgrades True -> False
        r_reimport = await api.post(
            "/api/requirements/req_e2e_1/e2e/import",
            json={"report": rep.model_dump(mode="json"), "purpose": "acceptance"},
        )
        assert r_reimport.status_code == 200
        assert r_reimport.json()["e2e_acceptance"]["status"] == "passed"
        assert r_reimport.json()["e2e_acceptance"]["latest_run"]["environment_confirmed"] is True


def test_b23_b24_real_sqlite_multiconnection_concurrency(tmp_path: Path) -> None:
    """B23, B24: Concurrent multi-connection ingest_e2e_run and create_e2e_waiver under SQLite WAL."""
    from concurrent.futures import ThreadPoolExecutor

    store, base_ctrl, _, repo_dir, verified_sha = _setup_controller(tmp_path)
    hub_dir = store.root
    plan = store.get("req_e2e_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": verified_sha}, plan.e2e_test_plan, revision=1)

    # B23a: 8 concurrent threads importing distinct run_ids via separate RequirementStore connections
    def _ingest_distinct(idx: int) -> int:
        local_store = RequirementStore(hub_dir)
        ctrl = RequirementController(_FakeWorkflow(), store=local_store)  # type: ignore[arg-type]
        ctrl._controllers[repo_dir.resolve()] = base_ctrl._controllers[repo_dir.resolve()]
        st = ctrl.import_e2e_report(
            "req_e2e_1",
            _sample_report(run_id=f"conc-run-{idx}", snapshot=snap, passed=True),
            purpose="acceptance",
            environment_confirmed=True,
        )
        assert st.e2e_acceptance.latest_run is not None
        return st.e2e_acceptance.latest_run.sequence

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_ingest_distinct, range(8)))

    runs = store.list_e2e_runs("req_e2e_1")
    assert [r.sequence for r in runs] == list(range(1, 9))

    # B23b: 6 concurrent threads importing the exact same run_id -> idempotent single row
    def _ingest_same(_: int) -> int:
        local_store = RequirementStore(hub_dir)
        ctrl = RequirementController(_FakeWorkflow(), store=local_store)  # type: ignore[arg-type]
        ctrl._controllers[repo_dir.resolve()] = base_ctrl._controllers[repo_dir.resolve()]
        ctrl.import_e2e_report(
            "req_e2e_1",
            _sample_report(run_id="conc-shared-id", snapshot=snap, passed=True),
            purpose="acceptance",
            environment_confirmed=True,
        )
        return 1

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_ingest_same, range(6)))

    all_runs = store.list_e2e_runs("req_e2e_1")
    assert len([r for r in all_runs if r.e2e_run_id == "conc-shared-id"]) == 1

    # B24: 6 concurrent threads racing to create an active waiver -> exactly 1 succeeds
    def _race_waive(idx: int) -> str:
        local_store = RequirementStore(hub_dir)
        waiver = E2eWaiverRecord(
            requirement_id="req_e2e_1",
            waiver_id=f"wvr_conc_{idx}",
            reason=f"race {idx}",
            waived_at=datetime.now(timezone.utc),
            snapshot=snap,
        )
        try:
            local_store.create_e2e_waiver(waiver)
            return "ok"
        except ValueError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(_race_waive, range(6)))

    assert outcomes.count("ok") == 1
    assert outcomes.count("conflict") == 5
    assert len(store.list_e2e_waivers("req_e2e_1")) == 1
