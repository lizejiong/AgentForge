"""Exercise the requirement dispatcher with the real Runner and public refund fixture."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentforge.e2e.installation import resolve_runner, runner_directory
from agentforge.e2e.models import E2ePlannedCase, E2eTestPlan
from agentforge.kernel import process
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

API_CASE = "ORDER-API-ONLY"
UI_CASE = "ORDER-REFUND-UI"
SENSITIVE_CASE = "PAYMENT-SENSITIVE"
RETRY_CASE = "FLAKY-RETRY"
BROKEN_CASE = "BROKEN-EVIDENCE"


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def _seed_requirement(root: Path, repo: Path, sha: str, cases: list[str]) -> tuple[RequirementController, SimpleNamespace]:
    store = RequirementStore(root / "hub")
    project = BusinessProject(
        project_id="refund", name="Order Refund",
        repositories=[Repository(repo_id="orders", path=str(repo))],
    )
    store.save_project(project)
    plan = DeliveryPlan(
        goal="Verify order refund",
        repositories=[PlannedRepository(repo_id="orders", role="write", scope="API and UI")],
        requirements=[RequirementItem(
            id="REQ-ORDER", title="Order refund", description="Refund through browser", repo_ids=["orders"],
        )],
        acceptance=[AcceptanceItem(
            id="AC-ORDER", description="Refund state matches", req_ids=["REQ-ORDER"],
            repo_ids=["orders"], scope="repository",
        )],
        e2e_test_plan=E2eTestPlan(
            enabled=True, target_repo_id="orders",
            cases=[E2ePlannedCase(
                case_id=case, ac_ids=["AC-ORDER"], action="create",
                target_path="e2e/specs/refund.spec.yaml", summary=case, required=True,
                kind="api_flow" if case == API_CASE else "web_ui",
            ) for case in cases],
        ),
    )
    store.create(RequirementRecord(
        requirement_id="refund-1", project_id="refund", title="Order Refund",
        created_at="2026-12-16T10:00:00+00:00", approved_at="2026-12-16T10:01:00+00:00",
        candidates=[Candidate(repo_id="orders", path=str(repo), base_ref="main", base_commit_sha=sha)],
        sources=[], plan=plan, run_ids={"orders": "delivery-1"},
    ))
    run = SimpleNamespace(repo_path=str(repo))
    status = SimpleNamespace(
        status="COMPLETED", report_valid=True, integration_branch="main",
        verified_commit_sha=sha, current_stage="stage3", current_step="done",
        pause_context={}, report_validity_detail="", error=None,
    )
    delivery = SimpleNamespace(
        get_status=lambda _: status, store=SimpleNamespace(get_run=lambda _: run),
    )
    ctrl = RequirementController(SimpleNamespace(controller=delivery), store=store)
    ctrl._controllers[repo.resolve()] = delivery
    return ctrl, status


def _fixture_command(repo: Path) -> tuple[str, str]:
    root = runner_directory()
    try:
        command, _ = resolve_runner()
    except (OSError, RuntimeError) as exc:
        if os.getenv("AGENTFORGE_PLATFORM_TEST") == "1":
            pytest.fail(str(exc))
        pytest.skip(str(exc))
    node = command[0]
    fixture = root / "dist" / "tests" / "fixtures"
    spec_module = (fixture / "order-refund-spec.js").as_uri()
    spec = subprocess.check_output(
        [node, "--input-type=module", "-e",
         f"import {{ FULL_SPEC_YAML }} from {json.dumps(spec_module)}; process.stdout.write(FULL_SPEC_YAML);"],
        encoding="utf-8",
    )
    (repo / "e2e" / "specs").mkdir(parents=True)
    (repo / "e2e" / "nodes").mkdir()
    (repo / "e2e" / "specs" / "refund.spec.yaml").write_text(spec, encoding="utf-8")
    (repo / "e2e" / "nodes" / "index.mjs").write_text(
        f'export {{ createOrderFixtureNodes as createNodes }} from "{(fixture / "order-nodes.js").as_uri()}";',
        encoding="utf-8",
    )
    (repo / "serve.mjs").write_text(
        f'''import {{ startOrderRefundFixtureServer }} from "{(fixture / "order-refund-server.js").as_uri()}";
const server = await startOrderRefundFixtureServer(Number(process.argv[2] || 0));
console.log(JSON.stringify({{ baseUrl: server.baseUrl }}));
''',
        encoding="utf-8",
    )
    name = "refund-fixture"
    (repo / "package.json").write_text(json.dumps({"name": name, "private": True}), encoding="utf-8")
    (repo / "package-lock.json").write_text(json.dumps({
        "name": name, "lockfileVersion": 3, "packages": {"": {"name": name}},
    }), encoding="utf-8")
    return node, "serve.mjs"


def _assert_recording(report: Path, record: dict) -> None:
    assert record["video_status"] == "playable"
    video = report / record["video_path"]
    assert video.stat().st_size > 1000
    with video.open("rb") as handle:
        assert handle.read(4) == bytes.fromhex("1a45dfa3")  # WebM EBML header


@pytest.mark.parametrize("browser", [False, True], ids=["api-without-browser", "chromium"])
async def test_refund_through_requirement_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, browser: bool,
) -> None:
    if browser and "AGENTFORGE_PLATFORM_TEST" not in os.environ:
        pytest.skip("set AGENTFORGE_PLATFORM_TEST=1 after installing Chromium and FFmpeg")

    repo = tmp_path / "订单 退款"
    repo.mkdir()
    node, server = _fixture_command(repo)
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit", "-m", "Refund fixture")
    sha = _git(repo, "rev-parse", "HEAD")

    cases = [UI_CASE, SENSITIVE_CASE, RETRY_CASE, API_CASE] if browser else [API_CASE]
    ctrl, delivery = _seed_requirement(tmp_path, repo, sha, cases)
    server_proc = None
    if browser:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        frontend = {
            "frontend_service_mode": "managed",
            "dev_server_command": [node, server, str(port)],
            "dev_server_ready_url": f"{url}/health",
        }
    else:
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "no browsers installed"))
        server_proc = await process.spawn(node, server, cwd=repo, stdout=asyncio.subprocess.PIPE)
        line = await asyncio.wait_for(server_proc.stdout.readline(), timeout=15)
        url = json.loads(line)["baseUrl"]
        frontend = {"frontend_service_mode": "external"}

    options = dict(
        base_url=url, sync=True, environment_confirmed=True, auth_mode="password",
        login_url="/api/login", auth_user="tester", auth_pass="secret123",
        env_overrides={"E2E_VIDEO": "on" if browser else "off"},
        **frontend,
    )
    try:
        run_id, summary, status = await ctrl.run_e2e("refund-1", **options)
        assert summary is not None and summary.status == "passed", (summary, status.e2e_acceptance)
        assert summary.execution_complete and summary.required_all_passed
        assert summary.snapshot.versions == {"orders": sha}
        assert status.status == "accepted"
        out = Path(summary.report_dir)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        report = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        assert manifest["required_case_ids"] == cases
        assert not (ctrl.store.root / "e2e_worktrees" / "refund-1" / run_id).exists()
        assert "secret123" not in (out / "summary.json").read_text(encoding="utf-8")
        assert report["browser_launched"] is browser
        assert report["runtime_versions"]["runner"] == manifest["expected_versions"]["runner"]
        assert report["runtime_versions"]["playwright"] == manifest["expected_versions"]["playwright"]
        if browser:
            assert report["runtime_versions"]["browser_revision"] == manifest["expected_versions"]["browser_revision"]
            assert (out / "dev-server.log").is_file()
            found = {case["case_id"]: case for case in report["cases"]}
            _assert_recording(out, found[UI_CASE])
            assert found[SENSITIVE_CASE]["video_path"] is None
            assert found[SENSITIVE_CASE]["screenshot_path"] is None
            durable = found[RETRY_CASE]["attempts"]
            assert [attempt["status"] for attempt in durable] == ["failed", "passed"]
            assert durable[0]["video_path"] != durable[1]["video_path"]
            for attempt in durable:
                _assert_recording(out, attempt)

            _, diagnostic, _ = await ctrl.run_e2e(
                "refund-1", purpose="diagnostic", scope="all", case_ids=[BROKEN_CASE], **options,
            )
            assert diagnostic is not None
            diag_out = Path(diagnostic.report_dir)
            diag_raw = (diag_out / "summary.json").read_text(encoding="utf-8")
            broken = json.loads(diag_raw)["cases"][0]
            assert broken["status"] == "failed"
            assert (diag_out / broken["screenshot_path"]).stat().st_size > 1000
            assert "super_secret_jwt_123" not in diag_raw
            assert ctrl.status("refund-1").status == "accepted"

        _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
             "commit", "--allow-empty", "-m", "New untested commit")
        delivery.verified_commit_sha = _git(repo, "rev-parse", "HEAD")
        assert ctrl.status("refund-1").e2e_acceptance.status != "passed"
    finally:
        if server_proc is not None:
            process.signal_group(server_proc.pid, force=True)
            await server_proc.wait()
            process.release(server_proc.pid)
