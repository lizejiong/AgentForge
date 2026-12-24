"""Single-machine dynamic port and evidence tests using real local HTTP processes."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from threading import Thread

import pytest

from agentforge.e2e._dynamic_port import (
    available,
    expand,
    lease_port,
    listener_identity,
)
from agentforge.e2e.config import ProjectE2eConfig
from agentforge.e2e.models import E2ePlannedCase, E2eRunSummary, E2eTestPlan
from agentforge.e2e.runner import E2eRunConfig, E2eRunner, recover_stale_e2e_runs
from agentforge.e2e.snapshot import build_acceptance_snapshot
from agentforge.kernel.lock import get_process_start_time
from agentforge.requirements.models import RequirementRecord
from agentforge.requirements.store import RequirementStore

_TEMPLATE = "http://{AF_E2E_HOST}:{AF_E2E_PORT}"

_SERVER = """
import os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(os.path.basename(os.getcwd()).encode())
HTTPServer((sys.argv[1], int(sys.argv[2])), Handler).serve_forever()
"""

_RUNNER = """
import json, os, pathlib, sys, urllib.request, time
out = pathlib.Path(os.environ["E2E_OUTPUT_DIR"])
url = os.environ["E2E_BASE_URL"]
assert int(os.environ["AF_E2E_PORT"]) == int(url.rsplit(":", 1)[-1])
assert os.environ["AF_E2E_HOST"] == "127.0.0.1"
assert urllib.request.urlopen(url, timeout=2).read().decode() == pathlib.Path.cwd().name
(out / "alive").touch()
peer = pathlib.Path(os.environ["PEER_SIGNAL"])
deadline = time.monotonic() + 10
while not peer.exists():
    assert time.monotonic() < deadline, "concurrent E2E service never reached its runner"
    time.sleep(.03)
assert urllib.request.urlopen(url, timeout=2).read().decode() == pathlib.Path.cwd().name
manifest = json.loads(pathlib.Path(sys.argv[sys.argv.index("--manifest") + 1]).read_text())
(out / "summary.json").write_text(json.dumps({
    "schema_version": "1.0",
    "e2e_run_id": os.environ["E2E_RUN_ID"],
    "requirement_id": os.environ["E2E_REQUIREMENT_ID"],
    "repo_id": os.environ["E2E_REPO_ID"],
    "base_url": url,
    "scope": "req",
    "snapshot": manifest["snapshot"],
    "execution_status": "completed",
    "browser_launched": False,
    "started_at": "2026-12-23T10:00:00Z",
    "finished_at": "2026-12-23T10:00:01Z",
    "duration_ms": 1000,
    "planned_case_count": 1,
    "counts": {"total": 1, "passed": 1},
    "cases": [{"case_id": "AC-API", "slug": "ac-api", "name": "Real API fixture", "status": "passed"}],
}))
"""


def _store(tmp_path: Path) -> RequirementStore:
    store = RequirementStore(tmp_path / "hub")
    store.create(RequirementRecord(
        requirement_id="req_dynamic", project_id="proj", title="Dynamic E2E",
        created_at="2026-12-23T10:00:00Z", candidates=[], sources=[],
    ))
    return store


def _pool(monkeypatch: pytest.MonkeyPatch, *, width: int = 15) -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        first = sock.getsockname()[1]
    if first + width > 65535:
        first -= width
    monkeypatch.setenv("AGENTFORGE_E2E_PORT_RANGE", f"{first}-{first + width}")
    return first


def _config(store: RequirementStore, tmp_path: Path, run_id: str, server: Path) -> E2eRunConfig:
    worktree = tmp_path / run_id
    worktree.mkdir()
    snapshot = build_acceptance_snapshot(
        {"app": "a" * 40},
        E2eTestPlan(enabled=True, target_repo_id="app", cases=[
            E2ePlannedCase(case_id="AC-API", action="create", target_path="e2e/test.spec.yaml",
                           summary="Real API fixture", kind="api_flow"),
        ]),
        revision=1,
    )
    return E2eRunConfig(
        e2e_run_id=run_id, requirement_id="req_dynamic", repo_id="app",
        snapshot=snapshot, required_case_ids=["AC-API"], environment_confirmed=True,
        repo_path=worktree, worktree_path=worktree,
        output_dir=store.root / "e2e_runs" / "req_dynamic" / run_id,
        base_url=_TEMPLATE, frontend_service_mode="managed", managed_port_mode="auto",
        dev_server_command=[sys.executable, str(server), "{AF_E2E_HOST}", "{AF_E2E_PORT}"],
        dev_server_ready_timeout_sec=4, timeout_sec=15,
    )


def test_auto_config_templates_and_reserved_ports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _pool(monkeypatch, width=5)
    monkeypatch.setenv("AGENTFORGE_PORT", str(first))
    monkeypatch.setenv("AGENTFORGE_LISTEN_PORT", str(first + 1))
    settings = ProjectE2eConfig(frontend_service_mode="managed", managed_port_mode="auto",
                                base_url=_TEMPLATE, dev_server_command=["python"])
    assert settings.base_url == _TEMPLATE
    with pytest.raises(ValueError, match="requires"):
        ProjectE2eConfig(frontend_service_mode="managed", managed_port_mode="auto",
                         base_url="http://127.0.0.1:18000", dev_server_command=["python"])
    with pytest.raises(ValueError, match="loopback"):
        ProjectE2eConfig(frontend_service_mode="managed", managed_port_mode="auto",
                         base_url="http://0.0.0.0:{AF_E2E_PORT}", dev_server_command=["python"])
    config = _config(_store(tmp_path), tmp_path, "e2e_config", tmp_path / "server.py")
    config.env_overrides.update(E2E_LOGIN_URL=_TEMPLATE + "/login", UNRELATED="{AF_E2E_PORT}")
    with lease_port(tmp_path / "ports", "req_dynamic", "e2e_config") as lease:
        assert lease.port not in (first, first + 1)
        expanded = expand(config, lease.port)
        assert expanded.env_overrides["E2E_LOGIN_URL"] == f"http://127.0.0.1:{lease.port}/login"
        assert expanded.env_overrides["UNRELATED"] == "{AF_E2E_PORT}"
        assert expanded.dev_server_env["AF_E2E_PORT"] == str(lease.port)
        assert config.base_url == _TEMPLATE
        assert lease.confirm_clean()


@pytest.mark.asyncio
async def test_concurrent_auto_managed_real_services(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pool(monkeypatch)
    monkeypatch.setenv("AGENTFORGE_MAX_CONCURRENT_E2E", "2")
    store = _store(tmp_path)
    server = tmp_path / "server.py"
    server.write_text(_SERVER, encoding="utf-8")
    runner_script = tmp_path / "runner.py"
    runner_script.write_text(_RUNNER, encoding="utf-8")
    monkeypatch.setattr("agentforge.e2e.runner.resolve_runner", lambda: ([sys.executable, str(runner_script)], None))
    one = _config(store, tmp_path, "e2e_one", server)
    two = _config(store, tmp_path, "e2e_two", server)
    one.env_overrides["PEER_SIGNAL"] = str(two.output_dir / "alive")
    two.env_overrides["PEER_SIGNAL"] = str(one.output_dir / "alive")
    runner = E2eRunner(store)
    results = await asyncio.gather(runner.execute(one), runner.execute(two))
    assert all(result.status == "passed" and result.required_all_passed for result in results), results
    ports = {result.managed_port for result in results}
    assert len(ports) == 2
    for result in results:
        assert result.managed_service_pid and result.managed_service_start and result.managed_service_runtime_id
        assert not result.cleanup_pending
        assert result.managed_port is not None and available(result.managed_port)
        assert result.base_url == f"http://127.0.0.1:{result.managed_port}"
        assert not (Path(result.report_dir) / "runner.pid.json").exists()
        saved, _ = store.get_e2e_run("req_dynamic", result.e2e_run_id)
        assert saved == result
    assert not list((store.root / "e2e_locks" / "ports").glob("*.lease.json"))


def test_crashed_lease_is_quarantined_across_processes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pool(monkeypatch)
    root = tmp_path / "ports"
    with lease_port(root, "req_dynamic", "e2e_old") as old:
        marker = old.marker
        env = dict(os.environ)
        child = subprocess.run([
            sys.executable, "-c",
            "from pathlib import Path; from agentforge.e2e._dynamic_port import lease_port; "
            "import sys\nwith lease_port(Path(sys.argv[1]), 'req', 'child') as lease:\n print(lease.port); assert lease.confirm_clean()",
            str(root),
        ], env=env, capture_output=True, text=True, check=True)
        assert int(child.stdout.strip()) != old.port
        # Simulate a crash: no cleanup confirmation.
    assert marker.exists()
    with lease_port(root, "req_dynamic", "e2e_new") as new:
        assert new.port != old.port
        assert new.confirm_clean()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group recovery fixture")
@pytest.mark.asyncio
@pytest.mark.parametrize("valid_identity", [True, False])
async def test_recovery_reconciles_only_matching_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valid_identity: bool,
) -> None:
    _pool(monkeypatch)
    store = _store(tmp_path)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    server = tmp_path / "server.py"
    server.write_text(_SERVER, encoding="utf-8")
    root = store.root / "e2e_locks" / "ports"
    out = store.root / "e2e_runs" / "req_dynamic" / "e2e_orphan"
    out.mkdir(parents=True)
    with lease_port(root, "req_dynamic", "e2e_orphan") as lease:
        proc = subprocess.Popen([sys.executable, str(server), "127.0.0.1", str(lease.port)],
                                cwd=worktree, start_new_session=True)
        reaper = Thread(target=proc.wait, daemon=True)
        reaper.start()
        try:
            start = get_process_start_time(proc.pid)
            for _ in range(100):
                if listener_identity(proc.pid, start, lease.port):
                    break
                await asyncio.sleep(.04)
            assert listener_identity(proc.pid, start, lease.port)
            assert listener_identity(os.getpid(), get_process_start_time(os.getpid()), lease.port) is None
            (out / "runner.pid.json").write_text(json.dumps({
                **lease.identity, "dev_server_managed": True,
                "dev_server_pid": proc.pid, "dev_server_pgid": proc.pid,
                "dev_server_start": start if valid_identity else "wrong:reused-pid",
                "worktree_path": str(worktree),
            }), encoding="utf-8")
            store.create_e2e_run(E2eRunSummary(
                e2e_run_id="e2e_orphan", requirement_id="req_dynamic", sequence=1,
                status="running", report_dir=str(out), started_at=datetime.now(timezone.utc),
            ))
        except BaseException:
            proc.kill()
            proc.wait()
            raise
    try:
        recovered = await recover_stale_e2e_runs(store, store.root / "e2e_runs")
        assert recovered[0].status == "interrupted"
        assert recovered[0].cleanup_pending is not valid_identity
        if valid_identity:
            reaper.join(timeout=2)
            assert proc.poll() is not None
            assert not lease.marker.exists()
            assert available(lease.port)
        else:
            assert proc.poll() is None
            assert lease.marker.exists()
            assert (out / "runner.pid.json").is_file()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
