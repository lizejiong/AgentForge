"""Unit and subprocess integration tests for Batch 2C E2eRunner (C01–C11), worktree isolation, and lease-safe recovery."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

import pytest

from agentforge.e2e.acceptance import evaluate_e2e_acceptance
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
from agentforge.e2e.runner import (
    E2eRunConfig,
    E2eRunLease,
    E2eRunner,
    cleanup_e2e_artifacts,
    recover_stale_e2e_runs,
    redact_secrets,
)
from agentforge.e2e.snapshot import build_acceptance_snapshot
from agentforge.kernel.lock import (
    RunLockBusyError,
    TerminationResult,
    get_process_start_time,
    is_pgid_alive,
)
from agentforge.requirements.models import (
    AcceptanceItem,
    DeliveryPlan,
    PlannedRepository,
    RequirementItem,
    RequirementRecord,
)
from agentforge.requirements.store import RequirementStore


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
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=path, check=True, capture_output=True, text=True
    )
    return res.stdout.strip()


def _setup_store_with_req(tmp_path: Path) -> tuple[RequirementStore, Path, Path, str]:
    repo_path = tmp_path / "repo"
    sha = _init_git_repo(repo_path)
    (repo_path / "node_modules" / ".bin").mkdir(parents=True)

    worktree_path = tmp_path / "worktree"
    subprocess.run(
        ["git", "-C", str(repo_path), "worktree", "add", "--detach", str(worktree_path), sha],
        check=True,
        capture_output=True,
    )

    store = RequirementStore(tmp_path / "hub")
    plan = DeliveryPlan(
        goal="E2E runner test",
        repositories=[PlannedRepository(repo_id="web-app", role="write", scope="UI")],
        requirements=[
            RequirementItem(id="REQ-1", title="Login", description="Login", repo_ids=["web-app"])
        ],
        acceptance=[
            AcceptanceItem(
                id="AC-1",
                description="Login",
                req_ids=["REQ-1"],
                repo_ids=["web-app"],
                scope="repository",
                required=True,
            )
        ],
        e2e_test_plan=E2eTestPlan(
            enabled=True,
            target_repo_id="web-app",
            cases=[
                E2ePlannedCase(
                    case_id="REQ-1-UI",
                    ac_ids=["AC-1"],
                    action="create",
                    target_path="e2e/specs/req1.spec.yaml",
                    summary="Login",
                    required=True,
                    kind="web_ui",
                )
            ],
        ),
    )
    store.create(
        RequirementRecord(
            requirement_id="req_run_1",
            project_id="proj",
            title="Runner Test",
            created_at="2026-12-16T10:00:00+00:00",
            approved_at="2026-12-16T10:01:00+00:00",
            candidates=[],
            sources=[],
            plan=plan,
        )
    )
    return store, repo_path, worktree_path, sha


def _write_fake_af_e2e(bin_dir: Path, script_body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "af-e2e"
    exe.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IRUSR)


def _sample_summary_json(
    *,
    req_id: str,
    run_id: str,
    repo_id: str | None = "web-app",
    scope: str = "req",
    base_url: str = "http://localhost:5173",
    snapshot: E2eAcceptanceSnapshot | None = None,
    passed: bool = True,
    execution_status: str = "completed",
) -> str:
    t0 = datetime.now(timezone.utc) - timedelta(seconds=5)
    status = "passed" if passed else "failed"
    rep = E2eReportSummaryV1(
        e2e_run_id=run_id,
        requirement_id=req_id,
        repo_id=repo_id,
        scope=scope,  # type: ignore[arg-type]
        base_url=base_url,
        snapshot=snapshot,
        counts=E2eCounts(total=1, passed=1 if passed else 0, failed=0 if passed else 1),
        duration_ms=250,
        execution_status=execution_status,  # type: ignore[arg-type]
        planned_case_count=1,
        started_at=t0,
        finished_at=t0 + timedelta(seconds=1),
        cases=[
            E2eCaseResult(
                case_id="REQ-1-UI",
                slug="req-1-ui",
                name="Login",
                status=status,  # type: ignore[arg-type]
                duration_ms=250,
                attempts=[E2eCaseAttempt(attempt=1, status=status, duration_ms=250)],  # type: ignore[arg-type]
            )
        ],
    )
    return rep.model_dump_json()


@pytest.mark.asyncio
async def test_c01_cli_protocol_and_worktree_isolation(tmp_path: Path) -> None:
    """C01: Python Runner passes TS-compatible CLI flags (`--requirement`, etc.) and `E2E_*` env vars."""
    store, repo_path, worktree_path, sha = _setup_store_with_req(tmp_path)
    plan = store.get("req_run_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": sha}, plan.e2e_test_plan, revision=1)

    argv_capture = tmp_path / "captured_argv.json"
    env_capture = tmp_path / "captured_env.json"
    report_payload = _sample_summary_json(
        req_id="req_run_1",
        run_id="e2e_pass_1",
        snapshot=snap,
        passed=True,
    )
    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import json, os, pathlib, sys
pathlib.Path({str(argv_capture)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
pathlib.Path({str(env_capture)!r}).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
(out / "summary.json").write_text({report_payload!r}, encoding="utf-8")
""",
    )

    out_dir = store.root / "e2e_runs" / "req_run_1" / "e2e_pass_1"
    cache_dir = store.root / "e2e_cache"
    runner = E2eRunner(store)
    result = await runner.execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_pass_1",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=out_dir,
            cache_dir=cache_dir,
            nodes_module="e2e/nodes/custom.mjs",
            case_ids=["REQ-1-UI"],
            tags=["@P0"],
            grep="Login",
            base_url="http://localhost:5173",
            environment_confirmed=True,
            snapshot=snap,
            required_case_ids=["REQ-1-UI"],
        )
    )

    argv = json.loads(argv_capture.read_text(encoding="utf-8"))
    env = json.loads(env_capture.read_text(encoding="utf-8"))

    # Must match TS CLI protocol; deprecated invalid flags must be absent
    for forbidden in ("--req", "--run-id", "--repo-id", "--base-url"):
        assert forbidden not in argv
    assert argv[:1] == ["run"]
    assert "--requirement" in argv and argv[argv.index("--requirement") + 1] == "req_run_1"
    assert "--scope" in argv and argv[argv.index("--scope") + 1] == "req"
    assert "--output-dir" in argv and argv[argv.index("--output-dir") + 1] == str(out_dir)
    assert "--cache-dir" in argv and argv[argv.index("--cache-dir") + 1] == str(cache_dir)
    assert "--manifest" in argv
    assert "--nodes-module" in argv and argv[argv.index("--nodes-module") + 1] == "e2e/nodes/custom.mjs"
    assert "--case-id" in argv and argv[argv.index("--case-id") + 1] == "REQ-1-UI"
    assert "--tag" in argv and argv[argv.index("--tag") + 1] == "@P0"
    assert "--grep" in argv and argv[argv.index("--grep") + 1] == "Login"

    assert env["E2E_BASE_URL"] == "http://localhost:5173"
    assert env["E2E_RUN_ID"] == "e2e_pass_1"
    assert env["E2E_REQUIREMENT_ID"] == "req_run_1"
    assert env["E2E_REPO_ID"] == "web-app"
    assert env["E2E_OUTPUT_DIR"] == str(out_dir)
    assert env["E2E_CACHE_DIR"] == str(cache_dir)

    assert result.status == "passed"
    assert result.origin == "local_run"
    assert result.execution_complete is True
    assert result.required_all_passed is True
    assert (out_dir / "manifest.json").is_file()
    assert not (worktree_path / "node_modules").exists()
    assert not (worktree_path / "node_modules").is_symlink()

    porcelain = subprocess.run(
        ["git", "-C", str(worktree_path), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert porcelain == ""


@pytest.mark.asyncio
async def test_c02_exit_code_2_with_stale_passing_summary_must_error(tmp_path: Path) -> None:
    """C02: Exit code 2 (CLI parse/config error) with a stale passing summary.json must be status=error."""
    store, repo_path, worktree_path, sha = _setup_store_with_req(tmp_path)
    plan = store.get("req_run_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": sha}, plan.e2e_test_plan, revision=1)

    out_dir = store.root / "e2e_runs" / "req_run_1" / "e2e_exit2"
    out_dir.mkdir(parents=True)
    # Pre-existing stale passing report from another requirement
    stale_payload = _sample_summary_json(
        req_id="req_other",
        run_id="e2e_old",
        snapshot=snap,
        passed=True,
    )
    (out_dir / "summary.json").write_text(stale_payload, encoding="utf-8")

    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        """
import sys
sys.stderr.write("Unknown option '--req'\\n")
sys.exit(2)
""",
    )

    runner = E2eRunner(store)
    res = await runner.execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_exit2",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=out_dir,
            base_url="http://localhost:5173",
            environment_confirmed=True,
            snapshot=snap,
            required_case_ids=["REQ-1-UI"],
        )
    )
    assert res.status == "error"
    assert res.execution_complete is False
    assert "Unknown option" in res.error_message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "exit_code", "expected_err"),
    [
        ({"run_id": "e2e_wrong"}, 0, "e2e_run_id mismatch"),
        ({"req_id": "req_wrong"}, 0, "requirement_id mismatch"),
        ({"repo_id": "other-repo"}, 0, "repo_id mismatch"),
        ({"scope": "all"}, 0, "scope mismatch"),
        ({"base_url": "http://localhost:9999"}, 0, "base_url mismatch"),
        ({"passed": False}, 0, "exited 0 despite failed/error"),
        ({"passed": True}, 1, "exited 1 despite zero failed/error"),
    ],
)
async def test_c03_report_identity_and_exit_code_mismatch_rejected(
    tmp_path: Path,
    override: dict[str, object],
    exit_code: int,
    expected_err: str,
) -> None:
    """C03: Report identity or exit-code/counts mismatch is rejected with status=error."""
    store, repo_path, worktree_path, sha = _setup_store_with_req(tmp_path)
    plan = store.get("req_run_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": sha}, plan.e2e_test_plan, revision=1)

    kwargs: dict[str, object] = {
        "req_id": "req_run_1",
        "run_id": "e2e_id_chk",
        "repo_id": "web-app",
        "scope": "req",
        "base_url": "http://localhost:5173",
        "snapshot": snap,
        "passed": True,
    }
    kwargs.update(override)
    payload = _sample_summary_json(**kwargs)  # type: ignore[arg-type]

    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import os, pathlib, sys
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
(out / "summary.json").write_text({payload!r}, encoding="utf-8")
sys.exit({exit_code})
""",
    )

    res = await E2eRunner(store).execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_id_chk",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=store.root / "e2e_runs" / "req_run_1" / "e2e_id_chk",
            base_url="http://localhost:5173",
            environment_confirmed=True,
            snapshot=snap,
            required_case_ids=["REQ-1-UI"],
        )
    )
    assert res.status == "error"
    assert res.execution_complete is False
    assert expected_err in res.error_message


@pytest.mark.asyncio
async def test_c04_missing_snapshot_or_repo_id_never_backfilled_from_config(tmp_path: Path) -> None:
    """C04: Missing snapshot/repo_id in diagnostic report is never backfilled; formal report fails as error."""
    store, repo_path, worktree_path, sha = _setup_store_with_req(tmp_path)
    plan = store.get("req_run_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": sha}, plan.e2e_test_plan, revision=1)

    diag_payload = _sample_summary_json(
        req_id="req_run_1",
        run_id="e2e_diag_no_snap",
        repo_id=None,
        snapshot=None,
        passed=True,
    )
    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import os, pathlib
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
(out / "summary.json").write_text({diag_payload!r}, encoding="utf-8")
""",
    )

    diag_res = await E2eRunner(store).execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_diag_no_snap",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=store.root / "e2e_runs" / "req_run_1" / "e2e_diag_no_snap",
            purpose="diagnostic",
            base_url="http://localhost:5173",
            environment_confirmed=True,
            snapshot=snap,
            required_case_ids=["REQ-1-UI"],
        )
    )
    assert diag_res.snapshot is None
    assert diag_res.repo_id == ""

    acc = evaluate_e2e_acceptance(
        plan.e2e_test_plan,
        snap,
        [diag_res],
        [],
        repos_ready=True,
        requirement_id="req_run_1",
    )
    assert acc.status != "passed"


@pytest.mark.asyncio
async def test_c05_outer_task_cancel_kills_pgid_reaps_and_cleans_pid_and_symlink(
    tmp_path: Path,
) -> None:
    """C05: Outer asyncio.Task.cancel() terminates pgid, reaps proc, removes PID & symlink, marks canceled."""
    store, repo_path, worktree_path, _ = _setup_store_with_req(tmp_path)
    pgid_marker = tmp_path / "child_pgid.txt"

    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import os, pathlib, time
pathlib.Path({str(pgid_marker)!r}).write_text(str(os.getpgid(0)), encoding="utf-8")
time.sleep(60)
""",
    )

    runner = E2eRunner(store)
    out_cancel = store.root / "e2e_runs" / "req_run_1" / "e2e_outer_cancel"
    task = asyncio.create_task(
        runner.execute(
            E2eRunConfig(
                requirement_id="req_run_1",
                e2e_run_id="e2e_outer_cancel",
                purpose="diagnostic",
                repo_id="web-app",
                repo_path=repo_path,
                worktree_path=worktree_path,
                output_dir=out_cancel,
                base_url="http://localhost:5173",
                timeout_sec=30.0,
            )
        )
    )

    for _ in range(50):
        if pgid_marker.is_file():
            break
        await asyncio.sleep(0.05)
    assert pgid_marker.is_file()
    pgid = int(pgid_marker.read_text(encoding="utf-8"))
    assert is_pgid_alive(pgid)
    assert (out_cancel / "runner.pid.json").is_file()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    for _ in range(30):
        if not is_pgid_alive(pgid):
            break
        await asyncio.sleep(0.05)
    assert not is_pgid_alive(pgid)
    assert not (out_cancel / "runner.pid.json").exists()
    assert not (worktree_path / "node_modules").is_symlink()

    saved, _ = store.get_e2e_run("req_run_1", "e2e_outer_cancel")
    assert saved.status == "canceled"
    assert saved.execution_complete is False


@pytest.mark.asyncio
async def test_c06_post_spawn_exception_and_incomplete_term_preserves_pid_file(
    tmp_path: Path,
) -> None:
    """C06: Post-spawn exception terminates pgid; PID file is retained if termination is not fully_clean."""
    store, repo_path, worktree_path, _ = _setup_store_with_req(tmp_path)
    pgid_marker = tmp_path / "child_pgid.txt"

    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import os, pathlib, time
pathlib.Path({str(pgid_marker)!r}).write_text(str(os.getpgid(0)), encoding="utf-8")
time.sleep(60)
""",
    )

    out_dir = store.root / "e2e_runs" / "req_run_1" / "e2e_post_exc"
    runner = E2eRunner(store)

    async def _boom(*_: object, **__: object) -> object:
        raise RuntimeError("boom after spawn")

    with (
        patch("agentforge.e2e.runner.asyncio.wait", side_effect=_boom),
        patch(
            "agentforge.e2e.runner.terminate_pgid_and_verify",
            return_value=TerminationResult(
                pgid_exited=False,
                remaining_dir_pids=[99999],
            ),
        ),
    ):
        with pytest.raises(RuntimeError, match="boom after spawn"):
            await runner.execute(
                E2eRunConfig(
                    requirement_id="req_run_1",
                    e2e_run_id="e2e_post_exc",
                purpose="diagnostic",
                    repo_id="web-app",
                    repo_path=repo_path,
                    worktree_path=worktree_path,
                    output_dir=out_dir,
                    base_url="http://localhost:5173",
                )
            )

    # Because mocked termination reported remaining_pids, runner.pid.json MUST NOT be deleted
    assert (out_dir / "runner.pid.json").is_file()
    saved, _ = store.get_e2e_run("req_run_1", "e2e_post_exc")
    assert saved.status == "error"
    assert "boom after spawn" in saved.error_message

    # Clean up the real spawned child process from the mocked test
    if pgid_marker.is_file():
        real_pgid = int(pgid_marker.read_text(encoding="utf-8"))
        try:
            os.killpg(real_pgid, 9)
        except ProcessLookupError:
            pass


@pytest.mark.asyncio
async def test_c07_managed_dev_server_start_probe_teardown_and_reuse(tmp_path: Path) -> None:
    """C07: Starts local dev server when port is closed, probes readiness, tears down; reuses if already running."""
    store, repo_path, worktree_path, sha = _setup_store_with_req(tmp_path)
    plan = store.get("req_run_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": sha}, plan.e2e_test_plan, revision=1)

    # Pick an unused port by binding and closing a socket
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    base_url = f"http://127.0.0.1:{port}"
    dev_script = tmp_path / "fake_dev.py"
    dev_script.write_text(
        f"""
import http.server, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")
    def log_message(self, *args):
        return
http.server.HTTPServer(("127.0.0.1", {port}), H).serve_forever()
""",
        encoding="utf-8",
    )

    payload1 = _sample_summary_json(
        req_id="req_run_1",
        run_id="e2e_dev_start",
        base_url=base_url,
        snapshot=snap,
        passed=True,
    )
    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import os, pathlib, urllib.request
with urllib.request.urlopen(os.environ["E2E_BASE_URL"], timeout=2) as r:
    assert r.status == 200
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
(out / "summary.json").write_text({payload1!r}, encoding="utf-8")
""",
    )

    out1 = store.root / "e2e_runs" / "req_run_1" / "e2e_dev_start"
    res1 = await E2eRunner(store).execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_dev_start",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=out1,
            base_url=base_url,
            environment_confirmed=True,
            snapshot=snap,
            required_case_ids=["REQ-1-UI"],
            dev_server_command=[sys.executable, str(dev_script)],
            dev_server_ready_timeout_sec=5.0,
        )
    )
    assert res1.status == "passed"
    assert (out1 / "dev-server.log").is_file()

    # Now start an existing server and verify dev_server_command is NOT launched
    class _OkHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"already-up")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _OkHandler)
    reuse_url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        payload2 = _sample_summary_json(
            req_id="req_run_1",
            run_id="e2e_dev_reuse",
            base_url=reuse_url,
            snapshot=snap,
            passed=True,
        )
        _write_fake_af_e2e(
            repo_path / "node_modules" / ".bin",
            f"""
import os, pathlib
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
(out / "summary.json").write_text({payload2!r}, encoding="utf-8")
""",
        )
        out2 = store.root / "e2e_runs" / "req_run_1" / "e2e_dev_reuse"
        res2 = await E2eRunner(store).execute(
            E2eRunConfig(
                requirement_id="req_run_1",
                e2e_run_id="e2e_dev_reuse",
                repo_id="web-app",
                repo_path=repo_path,
                worktree_path=worktree_path,
                output_dir=out2,
                base_url=reuse_url,
                environment_confirmed=True,
                snapshot=snap,
                required_case_ids=["REQ-1-UI"],
                frontend_service_mode="external",
                dev_server_command=[sys.executable, "-c", "import sys; sys.exit(99)"],
            )
        )
        assert res2.status == "passed"
        assert not (out2 / "dev-server.log").exists()
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_c08_secret_redaction_and_host_env_allowlist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C08: Unrelated host secrets are not passed to child env; secrets in error_message are redacted."""
    store, repo_path, worktree_path, _ = _setup_store_with_req(tmp_path)
    monkeypatch.setenv("UNRELATED_API_SECRET", "host_leak_987654")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_host_token")

    env_dump = tmp_path / "child_env.json"
    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import json, os, pathlib, sys
pathlib.Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
sys.stderr.write("Auth failed Bearer tok_super_secret_12345 at https://alice:my_pass_999@api.local/login cookie=sess_xyz_789\\n")
sys.exit(2)
""",
    )

    res = await E2eRunner(store).execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_redact",
                purpose="diagnostic",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=store.root / "e2e_runs" / "req_run_1" / "e2e_redact",
            base_url="http://localhost:5173",
            env_overrides={
                "E2E_AUTH_PASS": "my_pass_999",
                "E2E_AUTH_COOKIE": "sid=sess_xyz_789; theme=dark",
            },
        )
    )

    child_env = json.loads(env_dump.read_text(encoding="utf-8"))
    assert "UNRELATED_API_SECRET" not in child_env
    assert "GITHUB_TOKEN" not in child_env
    assert child_env["E2E_AUTH_PASS"] == "my_pass_999"

    assert res.status == "error"
    assert "tok_super_secret_12345" not in res.error_message
    assert "my_pass_999" not in res.error_message
    assert "sess_xyz_789" not in res.error_message
    assert "***" in res.error_message

    assert (
        redact_secrets("Cookie: a=1; b=2\nBearer abc.def", ["custom_secret_val"])
        == "Cookie: ***\nBearer ***"
    )


def test_c09_create_e2e_run_and_update_state_immutability(tmp_path: Path) -> None:
    """C09: create_e2e_run rejects duplicate/terminal; update_e2e_run_state preserves sequence & terminal immutability."""
    store, _, _, _ = _setup_store_with_req(tmp_path)
    t0 = datetime.now(timezone.utc) - timedelta(seconds=5)

    with pytest.raises(ValueError, match="non-terminal"):
        store.create_e2e_run(
            E2eRunSummary(
                e2e_run_id="e2e_bad_init",
                sequence=1,
                requirement_id="req_run_1",
                repo_id="web-app",
                status="passed",
                started_at=t0,
                finished_at=t0 + timedelta(seconds=1),
            )
        )

    created = store.create_e2e_run(
        E2eRunSummary(
            e2e_run_id="e2e_seq_1",
            sequence=99,
            requirement_id="req_run_1",
            repo_id="web-app",
            status="queued",
            started_at=t0,
        )
    )
    assert created.sequence == 1

    with pytest.raises(ValueError, match="已存在"):
        store.create_e2e_run(created)

    updated = store.update_e2e_run_state(
        created.model_copy(
            update={
                "sequence": 999,
                "status": "passed",
                "execution_complete": True,
                "planned_case_count": 1,
                "counts": E2eCounts(total=1, passed=1),
                "finished_at": t0 + timedelta(seconds=2),
            }
        )
    )
    assert updated.sequence == 1
    assert updated.status == "passed"

    with pytest.raises(ValueError, match="终态"):
        store.update_e2e_run_state(updated.model_copy(update={"status": "failed"}))


@pytest.mark.asyncio
async def test_c10_worktree_execution_mutual_exclusion(tmp_path: Path) -> None:
    """C10: Concurrent E2eRunner.execute on the same worktree raises RunLockBusyError."""
    store, repo_path, worktree_path, _ = _setup_store_with_req(tmp_path)
    started_marker = tmp_path / "run1_started.txt"

    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import pathlib, time
pathlib.Path({str(started_marker)!r}).write_text("1", encoding="utf-8")
time.sleep(5)
""",
    )

    runner = E2eRunner(store)
    task1 = asyncio.create_task(
        runner.execute(
            E2eRunConfig(
                requirement_id="req_run_1",
                e2e_run_id="e2e_wt_1",
                purpose="diagnostic",
                repo_id="web-app",
                repo_path=repo_path,
                worktree_path=worktree_path,
                output_dir=store.root / "e2e_runs" / "req_run_1" / "e2e_wt_1",
                base_url="http://localhost:5173",
                timeout_sec=10.0,
            )
        )
    )

    for _ in range(50):
        if started_marker.is_file():
            break
        await asyncio.sleep(0.05)
    assert started_marker.is_file()

    with pytest.raises(RunLockBusyError):
        await runner.execute(
            E2eRunConfig(
                requirement_id="req_run_1",
                e2e_run_id="e2e_wt_2",
                purpose="diagnostic",
                repo_id="web-app",
                repo_path=repo_path,
                worktree_path=worktree_path,
                output_dir=store.root / "e2e_runs" / "req_run_1" / "e2e_wt_2",
                base_url="http://localhost:5173",
            )
        )

    await runner.cancel("req_run_1", "e2e_wt_1")
    res1 = await task1
    assert res1.status == "canceled"


@pytest.mark.asyncio
async def test_c11_lease_safe_startup_recovery_and_rolling_cleanup(tmp_path: Path) -> None:
    """C11: Lease-safe startup recovery skips active locks, kills orphan pgids, and prunes diagnostics first."""
    store, _, worktree_path, _ = _setup_store_with_req(tmp_path)
    t0 = datetime.now(timezone.utc) - timedelta(seconds=5)

    # 1. Busy lease: another worker still holds runner.lock -> MUST NOT be reset
    busy_dir = store.root / "e2e_runs" / "req_run_1" / "e2e_busy"
    busy_dir.mkdir(parents=True)
    store.create_e2e_run(
        E2eRunSummary(
            e2e_run_id="e2e_busy",
            sequence=1,
            requirement_id="req_run_1",
            repo_id="web-app",
            status="running",
            report_dir=str(busy_dir),
            started_at=t0,
        )
    )
    active_lease = E2eRunLease(busy_dir / "runner.lock")
    active_lease.acquire()

    # 2. Orphaned run: lock is free, orphaned subprocess pgid is still alive -> kill pgid & mark interrupted
    orphan_dir = store.root / "e2e_runs" / "req_run_1" / "e2e_orphan"
    orphan_dir.mkdir(parents=True)
    orphan_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    orphan_pgid = os.getpgid(orphan_proc.pid)
    (orphan_dir / "runner.pid.json").write_text(
        json.dumps(
            {
                "pid": orphan_proc.pid,
                "start": get_process_start_time(orphan_proc.pid),
                "pgid": orphan_pgid,
                "requirement_id": "req_run_1",
                "e2e_run_id": "e2e_orphan",
                "worktree_path": str(worktree_path),
            }
        ),
        encoding="utf-8",
    )
    store.create_e2e_run(
        E2eRunSummary(
            e2e_run_id="e2e_orphan",
            sequence=2,
            requirement_id="req_run_1",
            repo_id="web-app",
            status="running",
            report_dir=str(orphan_dir),
            started_at=t0,
        )
    )

    reaper = Thread(target=orphan_proc.wait, daemon=True)
    reaper.start()
    try:
        recovered = await recover_stale_e2e_runs(store, store.root / "e2e_runs")
        reaper.join(timeout=2)
    finally:
        active_lease.release()
        try:
            orphan_proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            orphan_proc.kill()

    assert [r.e2e_run_id for r in recovered] == ["e2e_orphan"]
    assert not is_pgid_alive(orphan_pgid)
    assert not (orphan_dir / "runner.pid.json").exists()
    assert store.get_e2e_run("req_run_1", "e2e_busy")[0].status == "running"
    assert store.get_e2e_run("req_run_1", "e2e_orphan")[0].status == "interrupted"

    # 3. Rolling cleanup: diagnostic run pruned first
    diag_dir = store.root / "e2e_runs" / "req_run_1" / "e2e_diag"
    diag_dir.mkdir(parents=True)
    (diag_dir / "summary.json").write_text("{}", encoding="utf-8")
    diag_created = store.create_e2e_run(
        E2eRunSummary(
            e2e_run_id="e2e_diag",
            sequence=3,
            requirement_id="req_run_1",
            repo_id="web-app",
            purpose="diagnostic",
            status="running",
            report_dir=str(diag_dir),
            started_at=t0,
        )
    )
    store.update_e2e_run_state(
        diag_created.model_copy(
            update={
                "status": "passed",
                "counts": E2eCounts(total=1, passed=1),
                "execution_complete": True,
                "planned_case_count": 1,
                "finished_at": t0 + timedelta(seconds=1),
            }
        )
    )
    removed = cleanup_e2e_artifacts(store, "req_run_1", keep_last=2)
    assert diag_dir in removed
    assert not diag_dir.exists()
    assert len(store.list_e2e_runs("req_run_1")) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("case_kind", ["missing_snapshot", "wrong_snapshot", "missing_repo_id"])
async def test_c12_formal_acceptance_strict_snapshot_validation_preserves_dispatched_snapshot(
    tmp_path: Path,
    case_kind: str,
) -> None:
    """C12 (P0-1): Formal acceptance rejects missing/mismatched snapshot or missing repo_id as error, preserving running.snapshot."""
    store, repo_path, worktree_path, sha = _setup_store_with_req(tmp_path)
    plan = store.get("req_run_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": sha}, plan.e2e_test_plan, revision=1)
    wrong_snap = build_acceptance_snapshot({"web-app": sha}, plan.e2e_test_plan, revision=99)

    report_snap = None if case_kind == "missing_snapshot" else (wrong_snap if case_kind == "wrong_snapshot" else snap)
    report_repo = None if case_kind == "missing_repo_id" else "web-app"
    payload = _sample_summary_json(
        req_id="req_run_1",
        run_id="e2e_c12",
        repo_id=report_repo,
        snapshot=report_snap,
        passed=True,
    )
    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import os, pathlib
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
(out / "summary.json").write_text({payload!r}, encoding="utf-8")
""",
    )

    res = await E2eRunner(store).execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_c12",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=store.root / "e2e_runs" / "req_run_1" / "e2e_c12",
            purpose="acceptance",
            base_url="http://localhost:5173",
            environment_confirmed=True,
            snapshot=snap,
            required_case_ids=["REQ-1-UI"],
        )
    )
    assert res.status == "error"
    assert res.execution_complete is False
    assert res.snapshot == snap
    assert res.repo_id == "web-app"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_mode", ["missing_snapshot", "wrong_snapshot"])
async def test_c13_consecutive_runs_bad_snapshot_cannot_fallback_to_prior_passed(
    tmp_path: Path,
    bad_mode: str,
) -> None:
    """C13 (P0-2): After Run 1 passes, Run 2 with missing/wrong snapshot MUST fail gate as error (no fallback to Run 1)."""
    store, repo_path, worktree_path, sha = _setup_store_with_req(tmp_path)
    plan = store.get("req_run_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": sha}, plan.e2e_test_plan, revision=1)
    wrong_snap = build_acceptance_snapshot({"web-app": "deadbeef" * 5}, plan.e2e_test_plan, revision=1)

    runner = E2eRunner(store)

    # Run 1: valid formal acceptance run passes
    pass_payload = _sample_summary_json(
        req_id="req_run_1",
        run_id="e2e_seq_pass",
        snapshot=snap,
        passed=True,
    )
    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import os, pathlib
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
(out / "summary.json").write_text({pass_payload!r}, encoding="utf-8")
""",
    )
    r1 = await runner.execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_seq_pass",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=store.root / "e2e_runs" / "req_run_1" / "e2e_seq_pass",
            base_url="http://localhost:5173",
            environment_confirmed=True,
            snapshot=snap,
            required_case_ids=["REQ-1-UI"],
        )
    )
    assert r1.status == "passed"
    acc1 = evaluate_e2e_acceptance(
        plan.e2e_test_plan,
        snap,
        store.list_e2e_runs("req_run_1"),
        [],
        repos_ready=True,
        requirement_id="req_run_1",
    )
    assert acc1.status == "passed"

    # Run 2: latest formal acceptance run produces missing or wrong snapshot
    bad_payload = _sample_summary_json(
        req_id="req_run_1",
        run_id="e2e_seq_bad",
        snapshot=None if bad_mode == "missing_snapshot" else wrong_snap,
        passed=True,
    )
    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import os, pathlib
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
(out / "summary.json").write_text({bad_payload!r}, encoding="utf-8")
""",
    )
    r2 = await runner.execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_seq_bad",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=store.root / "e2e_runs" / "req_run_1" / "e2e_seq_bad",
            base_url="http://localhost:5173",
            environment_confirmed=True,
            snapshot=snap,
            required_case_ids=["REQ-1-UI"],
        )
    )
    assert r2.sequence > r1.sequence
    assert r2.status == "error"
    assert r2.snapshot == snap
    assert r2.execution_complete is False

    acc2 = evaluate_e2e_acceptance(
        plan.e2e_test_plan,
        snap,
        store.list_e2e_runs("req_run_1"),
        [],
        repos_ready=True,
        requirement_id="req_run_1",
    )
    assert acc2.status == "error"
    assert acc2.latest_acceptance_run is not None
    assert acc2.latest_acceptance_run.e2e_run_id == "e2e_seq_bad"


@pytest.mark.asyncio
async def test_c14_c15_dev_server_env_isolation_and_log_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C14 & C15 (P1-1): Dev server receives dev_server_env only (no E2E/model secrets) and dev-server.log redacts secrets."""
    import socket

    store, repo_path, worktree_path, sha = _setup_store_with_req(tmp_path)
    plan = store.get("req_run_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": sha}, plan.e2e_test_plan, revision=1)

    monkeypatch.setenv("OPENAI_API_KEY", "sk-host-model-key-9999")
    monkeypatch.setenv("E2E_AUTH_PASS", "host-test-pass-8888")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    dev_env_dump = tmp_path / "dev_env.json"

    dev_script = tmp_path / "dev_srv_env.py"
    dev_script.write_text(
        f"""
import http.server, json, os, pathlib, sys
pathlib.Path({str(dev_env_dump)!r}).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
print("Starting with Bearer tok_dev_secret_12345 https://u:pw_url_777@api.local Cookie: sid=ck_9999", flush=True)
print("Config secret=" + os.environ.get("VITE_INTERNAL_TOKEN", ""), flush=True)
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")
    def log_message(self, *args):
        return
http.server.HTTPServer(("127.0.0.1", {port}), H).serve_forever()
""",
        encoding="utf-8",
    )

    payload = _sample_summary_json(
        req_id="req_run_1",
        run_id="e2e_dev_env",
        base_url=base_url,
        snapshot=snap,
        passed=True,
    )
    _write_fake_af_e2e(
        repo_path / "node_modules" / ".bin",
        f"""
import os, pathlib
assert os.environ.get("E2E_AUTH_PASS") == "test_pw_secret_123"
assert os.environ.get("OPENAI_API_KEY") == "sk-test-vision-key-456"
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
(out / "summary.json").write_text({payload!r}, encoding="utf-8")
""",
    )

    out_dir = store.root / "e2e_runs" / "req_run_1" / "e2e_dev_env"
    res = await E2eRunner(store).execute(
        E2eRunConfig(
            requirement_id="req_run_1",
            e2e_run_id="e2e_dev_env",
            repo_id="web-app",
            repo_path=repo_path,
            worktree_path=worktree_path,
            output_dir=out_dir,
            base_url=base_url,
            environment_confirmed=True,
            snapshot=snap,
            required_case_ids=["REQ-1-UI"],
            env_overrides={
                "E2E_AUTH_PASS": "test_pw_secret_123",
                "E2E_AUTH_COOKIE": "sid=cookie_secret_456",
                "OPENAI_API_KEY": "sk-test-vision-key-456",
            },
            frontend_service_mode="managed",
            dev_server_command=[sys.executable, str(dev_script)],
            dev_server_env={
                "VITE_API_BASE_URL": "http://backend.staging.local:8080",
                "VITE_INTERNAL_TOKEN": "dev_tok_secret_987",
            },
            dev_server_ready_timeout_sec=5.0,
        )
    )
    assert res.status == "passed"

    dev_env = json.loads(dev_env_dump.read_text(encoding="utf-8"))
    assert dev_env["VITE_API_BASE_URL"] == "http://backend.staging.local:8080"
    assert "E2E_AUTH_PASS" not in dev_env
    assert "E2E_AUTH_COOKIE" not in dev_env
    assert "OPENAI_API_KEY" not in dev_env

    dev_log = (out_dir / "dev-server.log").read_text(encoding="utf-8")
    assert "tok_dev_secret_12345" not in dev_log
    assert "pw_url_777" not in dev_log
    assert "ck_9999" not in dev_log
    assert "dev_tok_secret_987" not in dev_log
    assert "***" in dev_log


@pytest.mark.asyncio
async def test_c16_managed_mode_refuses_occupied_port_and_external_never_killed(
    tmp_path: Path,
) -> None:
    """C16 (P1-2): Managed mode refuses occupied port without killing owner; external mode keeps user server alive."""
    store, repo_path, worktree_path, sha = _setup_store_with_req(tmp_path)
    plan = store.get("req_run_1").plan
    assert plan is not None and plan.e2e_test_plan is not None
    snap = build_acceptance_snapshot({"web-app": sha}, plan.e2e_test_plan, revision=1)

    class _UserHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"user-owned-service")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _UserHandler)
    user_url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # 1. Managed mode MUST refuse to silently reuse an occupied port
        with pytest.raises(RuntimeError, match="already occupied"):
            await E2eRunner(store).execute(
                E2eRunConfig(
                    requirement_id="req_run_1",
                    e2e_run_id="e2e_port_conflict",
                    repo_id="web-app",
                    repo_path=repo_path,
                    worktree_path=worktree_path,
                    output_dir=store.root / "e2e_runs" / "req_run_1" / "e2e_port_conflict",
                    base_url=user_url,
                    environment_confirmed=True,
                    snapshot=snap,
                    required_case_ids=["REQ-1-UI"],
                    frontend_service_mode="managed",
                    dev_server_command=[sys.executable, "-c", "import time; time.sleep(10)"],
                )
            )
        saved_conflict, _ = store.get_e2e_run("req_run_1", "e2e_port_conflict")
        assert saved_conflict.status == "error"

        # 2. User service MUST still be alive and serving requests
        import urllib.request

        with urllib.request.urlopen(user_url, timeout=2) as resp:
            assert resp.status == 200
            assert resp.read() == b"user-owned-service"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_c17_managed_dev_server_pid_persistence_and_crash_recovery(tmp_path: Path) -> None:
    """C17 (P1-2): Managed dev server PID/PGID is persisted and killed by recovery; external service is never killed."""
    store, _, worktree_path, _ = _setup_store_with_req(tmp_path)
    t0 = datetime.now(timezone.utc) - timedelta(seconds=5)

    # 1. Orphaned managed dev server -> recovery MUST kill dev_server_pgid and remove runner.pid.json
    managed_dir = store.root / "e2e_runs" / "req_run_1" / "e2e_orphan_dev"
    managed_dir.mkdir(parents=True)
    dev_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    dev_pgid = os.getpgid(dev_proc.pid)
    (managed_dir / "runner.pid.json").write_text(
        json.dumps(
            {
                "requirement_id": "req_run_1",
                "e2e_run_id": "e2e_orphan_dev",
                "worktree_path": str(worktree_path),
                "dev_server_managed": True,
                "dev_server_pid": dev_proc.pid,
                "dev_server_start": get_process_start_time(dev_proc.pid),
                "dev_server_pgid": dev_pgid,
            }
        ),
        encoding="utf-8",
    )
    store.create_e2e_run(
        E2eRunSummary(
            e2e_run_id="e2e_orphan_dev",
            sequence=1,
            requirement_id="req_run_1",
            repo_id="web-app",
            status="running",
            report_dir=str(managed_dir),
            started_at=t0,
        )
    )

    # 2. External service with dev_server_managed=False -> recovery MUST NOT kill its pgid
    ext_dir = store.root / "e2e_runs" / "req_run_1" / "e2e_orphan_ext"
    ext_dir.mkdir(parents=True)
    ext_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    ext_pgid = os.getpgid(ext_proc.pid)
    (ext_dir / "runner.pid.json").write_text(
        json.dumps(
            {
                "requirement_id": "req_run_1",
                "e2e_run_id": "e2e_orphan_ext",
                "worktree_path": str(worktree_path),
                "dev_server_managed": False,
                "dev_server_pid": ext_proc.pid,
                "dev_server_pgid": ext_pgid,
            }
        ),
        encoding="utf-8",
    )
    store.create_e2e_run(
        E2eRunSummary(
            e2e_run_id="e2e_orphan_ext",
            sequence=2,
            requirement_id="req_run_1",
            repo_id="web-app",
            status="running",
            report_dir=str(ext_dir),
            started_at=t0,
        )
    )

    reaper = Thread(target=dev_proc.wait, daemon=True)
    reaper.start()
    try:
        recovered = await recover_stale_e2e_runs(store, store.root / "e2e_runs")
        reaper.join(timeout=2)
        assert {r.e2e_run_id for r in recovered} == {"e2e_orphan_dev", "e2e_orphan_ext"}
        assert not is_pgid_alive(dev_pgid)
        assert not (managed_dir / "runner.pid.json").exists()
        # External user service MUST still be alive!
        assert is_pgid_alive(ext_pgid)
    finally:
        ext_proc.kill()
        ext_proc.wait(timeout=2)
        try:
            dev_proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            dev_proc.kill()
