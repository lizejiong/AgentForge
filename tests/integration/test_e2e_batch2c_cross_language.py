"""Real cross-language integration test for Batch 2C: Python E2eRunner -> real Batch 1 `af-e2e` CLI -> order-refund fixture -> SQLite -> RequirementController gate."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentforge.e2e.models import E2ePlannedCase, E2eTestPlan
from agentforge.e2e.runner import E2eRunConfig, E2eRunner
from agentforge.e2e.scaffold import install_local_e2e_core
from agentforge.e2e.snapshot import build_acceptance_snapshot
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
from agentforge.requirements.store import RequirementStore

REPO_ROOT = Path(__file__).resolve().parents[2]
E2E_CORE_ROOT = REPO_ROOT / "packages" / "e2e-core"


def _find_node22_dir() -> Path | None:
    candidates = [
        Path.home() / ".local" / "node" / "bin",
        Path(shutil.which("node") or "").parent,
    ]
    for bindir in candidates:
        node_bin = bindir / "node"
        if node_bin.exists():
            out = subprocess.check_output([str(node_bin), "-v"], text=True).strip().lstrip("v")
            major, minor = (int(p) for p in out.split(".")[:2])
            if major > 22 or (major == 22 and minor >= 19):
                return bindir
    return None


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


@pytest.mark.asyncio
@pytest.mark.skipif(_find_node22_dir() is None, reason="Node >=22.19.0 not available")
async def test_batch2c_real_python_runner_to_ts_af_e2e_order_refund_acceptance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node_dir = _find_node22_dir()
    assert node_dir is not None
    bin_js = E2E_CORE_ROOT / "dist" / "src" / "bin.js"
    fixture_srv_js = E2E_CORE_ROOT / "dist" / "tests" / "fixtures" / "order-refund-server.js"
    fixture_nodes_js = E2E_CORE_ROOT / "dist" / "tests" / "fixtures" / "order-nodes.js"
    if not bin_js.exists() or not fixture_srv_js.exists() or not fixture_nodes_js.exists():
        pytest.skip("packages/e2e-core/dist fixtures not built")

    monkeypatch.setenv("PATH", f"{node_dir}:{os.environ.get('PATH', '')}")

    # 1. Start the real order-refund fixture server in a Node subprocess
    srv_script = tmp_path / "start-fixture.mjs"
    srv_script.write_text(
        f"""
import {{ startOrderRefundFixtureServer }} from {fixture_srv_js.as_uri()!r};
const srv = await startOrderRefundFixtureServer();
console.log(JSON.stringify({{ baseUrl: srv.baseUrl }}));
const shutdown = async () => {{
  await srv.close();
  process.exit(0);
}};
process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);
""",
        encoding="utf-8",
    )
    srv_proc = subprocess.Popen(
        [str(node_dir / "node"), str(srv_script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert srv_proc.stdout is not None
        ready_line = srv_proc.stdout.readline().strip()
        assert ready_line, f"Fixture server failed to start: {srv_proc.stderr.read() if srv_proc.stderr else ''}"
        base_url = json.loads(ready_line)["baseUrl"]

        # 2. Initialize a real Git repo with order-refund E2E spec + fixture nodes
        repo_path = tmp_path / "order-web"
        repo_path.mkdir()
        (repo_path / "package.json").write_text(
            json.dumps({"name": "order-web", "private": True, "type": "module"}, indent=2) + "\n",
            encoding="utf-8",
        )
        (repo_path / "yarn.lock").write_text("", encoding="utf-8")
        (repo_path / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        (repo_path / "e2e" / "nodes").mkdir(parents=True)
        (repo_path / "e2e" / "specs").mkdir(parents=True)
        (repo_path / "e2e" / "nodes" / "index.mjs").write_text(
            f"""
import {{ createOrderFixtureNodes }} from {fixture_nodes_js.as_uri()!r};
export function createNodes() {{
  return createOrderFixtureNodes();
}}
""",
            encoding="utf-8",
        )
        (repo_path / "e2e" / "specs" / "order-refund.spec.yaml").write_text(
            """afterEach:
  - order.cleanup: {}

cases:
  - case_id: ORDER-API-ONLY
    name: Pure API order creation and status check
    tags: ["@api"]
    kind: api_flow
    ac_ids: ["AC-ORDER-API-001"]
    steps:
      - order.create:
          amount: 5000
      - order.assertStatus:
          expectedStatus: PAID
          expectedRefundAmount: 0
""",
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo_path, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_path, check=True)
        subprocess.run(["git", "config", "user.email", "tester@local"], cwd=repo_path, check=True)
        subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init order-web"], cwd=repo_path, check=True)
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo_path, text=True
        ).strip()

        # 3. Create clean Git worktree and install local @company/e2e-core
        wt = tmp_path / "order-web-wt"
        subprocess.run(
            ["git", "worktree", "add", "-q", str(wt), "-b", "feat/order-e2e"],
            cwd=repo_path,
            check=True,
        )
        install_local_e2e_core(wt, core_dir=E2E_CORE_ROOT)
        assert (wt / "node_modules" / ".bin" / "af-e2e").exists()

        # 4. Create requirement in SQLite store + RequirementController
        store = RequirementStore(tmp_path / "hub")
        store.save_project(
            BusinessProject(
                project_id="proj_order",
                name="Order Project",
                repositories=[Repository(repo_id="order-web", path=str(repo_path))],
            )
        )
        e2e_plan = E2eTestPlan(
            enabled=True,
            target_repo_id="order-web",
            cases=[
                E2ePlannedCase(
                    case_id="ORDER-API-ONLY",
                    ac_ids=["AC-ORDER-API-001"],
                    action="create",
                    target_path="e2e/specs/order-refund.spec.yaml",
                    summary="Pure API order creation and status check",
                    required=True,
                    kind="api_flow",
                )
            ],
        )
        plan = DeliveryPlan(
            goal="Verify order API E2E end-to-end",
            repositories=[PlannedRepository(repo_id="order-web", role="write", scope="API")],
            requirements=[
                RequirementItem(
                    id="REQ-ORDER",
                    title="Order API",
                    description="Create and verify order",
                    repo_ids=["order-web"],
                )
            ],
            acceptance=[
                AcceptanceItem(
                    id="AC-ORDER-API-001",
                    description="Order API works",
                    req_ids=["REQ-ORDER"],
                    repo_ids=["order-web"],
                    scope="repository",
                    required=True,
                )
            ],
            e2e_test_plan=e2e_plan,
        )
        store.create(
            RequirementRecord(
                requirement_id="req_order_1",
                project_id="proj_order",
                title="Order Refund E2E",
                created_at="2026-12-16T10:00:00+00:00",
                approved_at="2026-12-16T10:01:00+00:00",
                candidates=[
                    Candidate(
                        repo_id="order-web",
                        path=str(repo_path),
                        base_ref="main",
                        base_commit_sha=sha,
                    )
                ],
                sources=[],
                plan=plan,
                run_ids={"order-web": "run_order_1"},
            )
        )

        # 5. Execute real af-e2e via Python E2eRunner
        snap = build_acceptance_snapshot({"order-web": sha}, e2e_plan, revision=1)
        out_dir = store.root / "e2e_runs" / "req_order_1" / "e2e_real_1"
        cache_dir = store.root / "e2e_cache"
        runner = E2eRunner(store)
        run_summary = await runner.execute(
            E2eRunConfig(
                requirement_id="req_order_1",
                e2e_run_id="e2e_real_1",
                repo_id="order-web",
                repo_path=repo_path,
                worktree_path=wt,
                output_dir=out_dir,
                cache_dir=cache_dir,
                base_url=base_url,
                environment_confirmed=True,
                snapshot=snap,
                required_case_ids=["ORDER-API-ONLY"],
                env_overrides={
                    "E2E_LOGIN_URL": "/api/login",
                    "E2E_AUTH_USER": "tester",
                    "E2E_AUTH_PASS": "secret123",
                },
            )
        )

        # 6. Verify real execution report & persisted SQLite records
        assert run_summary.status == "passed"
        assert run_summary.origin == "local_run"
        assert run_summary.execution_complete is True
        assert run_summary.required_all_passed is True
        assert run_summary.repo_id == "order-web"
        assert run_summary.snapshot == snap
        assert run_summary.counts.total == 1
        assert run_summary.counts.passed == 1
        assert (out_dir / "summary.json").is_file()

        saved_summary, saved_detail = store.get_e2e_run("req_order_1", "e2e_real_1")
        assert saved_summary.status == "passed"
        assert saved_detail is not None
        assert [c.case_id for c in saved_detail.cases] == ["ORDER-API-ONLY"]
        assert saved_detail.cases[0].status == "passed"

        # Verify worktree remained clean
        porcelain = subprocess.check_output(
            ["git", "-C", str(wt), "status", "--porcelain"], text=True
        ).strip()
        assert porcelain == ""

        # 7. Verify RequirementController.status() accepts the requirement
        fake_repo_ctrl = _FakeRepoController(
            statuses={
                "run_order_1": SimpleNamespace(
                    status="COMPLETED",
                    report_valid=True,
                    integration_branch="feat/order-e2e",
                    verified_commit_sha=sha,
                    current_stage="stage3",
                    current_step="done",
                    pause_context={},
                    report_validity_detail="",
                    error=None,
                )
            },
            runs={"run_order_1": SimpleNamespace(repo_path=str(repo_path))},
        )
        fake_workflow = SimpleNamespace(controller=fake_repo_ctrl)
        ctrl = RequirementController(fake_workflow, store=store)  # type: ignore[arg-type]
        ctrl._controllers[repo_path.resolve()] = fake_repo_ctrl  # type: ignore[assignment]
        req_status = ctrl.status("req_order_1")
        assert req_status.e2e_acceptance is not None
        assert req_status.e2e_acceptance.status == "passed"
        assert req_status.status == "accepted"
    finally:
        srv_proc.terminate()
        try:
            srv_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            srv_proc.kill()


@pytest.mark.asyncio
@pytest.mark.skipif(_find_node22_dir() is None, reason="Node >=22.19.0 not available")
async def test_batch2c_real_python_runner_to_ts_af_e2e_order_refund_ui_chromium_acceptance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real cross-language UI integration: Python E2eRunner -> af-e2e CLI -> Chromium -> UI refund -> API assert -> SQLite -> RequirementController.status()."""
    node_dir = _find_node22_dir()
    assert node_dir is not None
    bin_js = E2E_CORE_ROOT / "dist" / "src" / "bin.js"
    fixture_srv_js = E2E_CORE_ROOT / "dist" / "tests" / "fixtures" / "order-refund-server.js"
    fixture_nodes_js = E2E_CORE_ROOT / "dist" / "tests" / "fixtures" / "order-nodes.js"
    if not bin_js.exists() or not fixture_srv_js.exists() or not fixture_nodes_js.exists():
        pytest.skip("packages/e2e-core/dist fixtures not built")

    monkeypatch.setenv("PATH", f"{node_dir}:{os.environ.get('PATH', '')}")

    # 1. Start real order-refund UI + API fixture server
    srv_script = tmp_path / "start-ui-fixture.mjs"
    srv_script.write_text(
        f"""
import {{ startOrderRefundFixtureServer }} from {fixture_srv_js.as_uri()!r};
const srv = await startOrderRefundFixtureServer();
console.log(JSON.stringify({{ baseUrl: srv.baseUrl }}));
const shutdown = async () => {{
  await srv.close();
  process.exit(0);
}};
process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);
""",
        encoding="utf-8",
    )
    srv_proc = subprocess.Popen(
        [str(node_dir / "node"), str(srv_script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert srv_proc.stdout is not None
        ready_line = srv_proc.stdout.readline().strip()
        assert ready_line, (
            f"Fixture server failed to start: {srv_proc.stderr.read() if srv_proc.stderr else ''}"
        )
        base_url = json.loads(ready_line)["baseUrl"]

        # 2. Initialize Git repo with ORDER-REFUND-UI (web_ui, Chromium + UI click + API assert)
        repo_path = tmp_path / "order-ui-web"
        repo_path.mkdir()
        (repo_path / "package.json").write_text(
            json.dumps({"name": "order-ui-web", "private": True, "type": "module"}, indent=2)
            + "\n",
            encoding="utf-8",
        )
        (repo_path / "yarn.lock").write_text("", encoding="utf-8")
        (repo_path / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        (repo_path / "e2e" / "nodes").mkdir(parents=True)
        (repo_path / "e2e" / "specs").mkdir(parents=True)
        (repo_path / "e2e" / "nodes" / "index.mjs").write_text(
            f"""
import {{ createOrderFixtureNodes }} from {fixture_nodes_js.as_uri()!r};
export function createNodes() {{
  return createOrderFixtureNodes();
}}
""",
            encoding="utf-8",
        )
        (repo_path / "e2e" / "specs" / "order-refund-ui.spec.yaml").write_text(
            """afterEach:
  - order.cleanup: {}

cases:
  - case_id: ORDER-REFUND-UI
    name: Order refund full flow with API seed, Chromium UI click, and deterministic backend assert
    tags: ["@P0", "@refund"]
    kind: web_ui
    ac_ids: ["AC-REFUND-001"]
    steps:
      - order.create:
          amount: 19900
      - order.openDetail: {}
      - order.uiRefund: {}
      - order.assertStatus:
          expectedStatus: REFUNDED
          expectedRefundAmount: 19900
""",
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo_path, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_path, check=True)
        subprocess.run(["git", "config", "user.email", "tester@local"], cwd=repo_path, check=True)
        subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init order-ui-web"], cwd=repo_path, check=True)
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo_path, text=True
        ).strip()

        # 3. Clean Git worktree + local @company/e2e-core install
        wt = tmp_path / "order-ui-web-wt"
        subprocess.run(
            ["git", "worktree", "add", "-q", str(wt), "-b", "feat/order-ui-e2e"],
            cwd=repo_path,
            check=True,
        )
        install_local_e2e_core(wt, core_dir=E2E_CORE_ROOT)

        # 4. Requirement + SQLite store
        store = RequirementStore(tmp_path / "hub")
        store.save_project(
            BusinessProject(
                project_id="proj_order_ui",
                name="Order UI Project",
                repositories=[Repository(repo_id="order-ui-web", path=str(repo_path))],
            )
        )
        e2e_plan = E2eTestPlan(
            enabled=True,
            target_repo_id="order-ui-web",
            cases=[
                E2ePlannedCase(
                    case_id="ORDER-REFUND-UI",
                    ac_ids=["AC-REFUND-001"],
                    action="create",
                    target_path="e2e/specs/order-refund-ui.spec.yaml",
                    summary="Order refund full UI flow with API seed and backend assert",
                    required=True,
                    kind="web_ui",
                )
            ],
        )
        plan = DeliveryPlan(
            goal="Verify order refund UI E2E end-to-end with Chromium",
            repositories=[PlannedRepository(repo_id="order-ui-web", role="write", scope="UI")],
            requirements=[
                RequirementItem(
                    id="REQ-REFUND-UI",
                    title="Order Refund UI",
                    description="Refund order via Chromium UI and assert backend status",
                    repo_ids=["order-ui-web"],
                )
            ],
            acceptance=[
                AcceptanceItem(
                    id="AC-REFUND-001",
                    description="User can refund order via UI",
                    req_ids=["REQ-REFUND-UI"],
                    repo_ids=["order-ui-web"],
                    scope="repository",
                    required=True,
                )
            ],
            e2e_test_plan=e2e_plan,
        )
        store.create(
            RequirementRecord(
                requirement_id="req_order_ui_1",
                project_id="proj_order_ui",
                title="Order Refund UI E2E",
                created_at="2026-12-16T10:00:00+00:00",
                approved_at="2026-12-16T10:01:00+00:00",
                candidates=[
                    Candidate(
                        repo_id="order-ui-web",
                        path=str(repo_path),
                        base_ref="main",
                        base_commit_sha=sha,
                    )
                ],
                sources=[],
                plan=plan,
                run_ids={"order-ui-web": "run_order_ui_1"},
            )
        )

        # 5. Execute real af-e2e CLI with Chromium (no vision model required)
        snap = build_acceptance_snapshot({"order-ui-web": sha}, e2e_plan, revision=1)
        out_dir = store.root / "e2e_runs" / "req_order_ui_1" / "e2e_ui_real_1"
        cache_dir = store.root / "e2e_cache"
        runner = E2eRunner(store)
        run_summary = await runner.execute(
            E2eRunConfig(
                requirement_id="req_order_ui_1",
                e2e_run_id="e2e_ui_real_1",
                repo_id="order-ui-web",
                repo_path=repo_path,
                worktree_path=wt,
                output_dir=out_dir,
                cache_dir=cache_dir,
                base_url=base_url,
                environment_confirmed=True,
                snapshot=snap,
                required_case_ids=["ORDER-REFUND-UI"],
                frontend_service_mode="external",
                env_overrides={
                    "E2E_LOGIN_URL": "/api/login",
                    "E2E_AUTH_USER": "tester",
                    "E2E_AUTH_PASS": "secret123",
                },
            )
        )

        # 6. Verify real Chromium UI execution report & SQLite persistence
        assert run_summary.status == "passed"
        assert run_summary.origin == "local_run"
        assert run_summary.execution_complete is True
        assert run_summary.required_all_passed is True
        assert run_summary.repo_id == "order-ui-web"
        assert run_summary.snapshot == snap
        assert run_summary.counts.total == 1
        assert run_summary.counts.passed == 1

        raw_report = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
        assert raw_report["browser_launched"] is True
        assert raw_report["cases"][0]["case_id"] == "ORDER-REFUND-UI"
        assert raw_report["cases"][0]["status"] == "passed"

        saved_summary, saved_detail = store.get_e2e_run("req_order_ui_1", "e2e_ui_real_1")
        assert saved_summary.status == "passed"
        assert saved_detail is not None
        assert [c.case_id for c in saved_detail.cases] == ["ORDER-REFUND-UI"]

        # 7. Verify RequirementController.status() accepts the requirement
        fake_repo_ctrl = _FakeRepoController(
            statuses={
                "run_order_ui_1": SimpleNamespace(
                    status="COMPLETED",
                    report_valid=True,
                    integration_branch="feat/order-ui-e2e",
                    verified_commit_sha=sha,
                    current_stage="stage3",
                    current_step="done",
                    pause_context={},
                    report_validity_detail="",
                    error=None,
                )
            },
            runs={"run_order_ui_1": SimpleNamespace(repo_path=str(repo_path))},
        )
        fake_workflow = SimpleNamespace(controller=fake_repo_ctrl)
        ctrl = RequirementController(fake_workflow, store=store)  # type: ignore[arg-type]
        ctrl._controllers[repo_path.resolve()] = fake_repo_ctrl  # type: ignore[assignment]
        req_status = ctrl.status("req_order_ui_1")
        assert req_status.e2e_acceptance is not None
        assert req_status.e2e_acceptance.status == "passed"
        assert req_status.status == "accepted"
    finally:
        srv_proc.terminate()
        try:
            srv_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            srv_proc.kill()
