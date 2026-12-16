"""Integration test for Batch 1D: af e2e init + Git worktree execution with strict output isolation."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

from agentforge.e2e.scaffold import scaffold_e2e_repo

REPO_ROOT = Path(__file__).resolve().parents[2]
E2E_CORE_ROOT = REPO_ROOT / "packages" / "e2e-core"


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _find_node22_bin() -> str | None:
    candidates = [
        Path.home() / ".local" / "node" / "bin" / "node",
        Path(shutil.which("node") or ""),
    ]
    for cand in candidates:
        if cand and cand.exists():
            out = subprocess.check_output([str(cand), "-v"], text=True).strip().lstrip("v")
            major, minor = (int(p) for p in out.split(".")[:2])
            if major > 22 or (major == 22 and minor >= 19):
                return str(cand)
    return None


@pytest.mark.skipif(_find_node22_bin() is None, reason="Node >=22.19.0 not available")
def test_scaffolded_repo_runs_af_e2e_in_clean_git_worktree(tmp_path: Path) -> None:
    node_bin = _find_node22_bin()
    assert node_bin is not None
    cli_js = E2E_CORE_ROOT / "dist" / "src" / "cli.js"
    if not cli_js.exists():
        pytest.skip("packages/e2e-core/dist/src/cli.js not built")

    # 1. Initialize a real Git repo and run af e2e init
    repo = tmp_path / "biz-web"
    repo.mkdir()
    (repo / "package.json").write_text(
        json.dumps({"name": "biz-web", "private": True, "type": "module"}, indent=2) + "\n",
        encoding="utf-8",
    )
    (repo / "yarn.lock").write_text("", encoding="utf-8")

    res = scaffold_e2e_repo(repo)
    assert res.package_manager == "yarn"

    # Verify committed package.json has NO developer machine absolute path
    pkg_text = (repo / "package.json").read_text(encoding="utf-8")
    assert str(E2E_CORE_ROOT) not in pkg_text
    assert '"@company/e2e-core": "^0.1.0"' in pkg_text

    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init biz-web"], cwd=repo, check=True)

    # 2. Create a clean Git worktree and symlink @company/e2e-core inside gitignored node_modules
    wt = tmp_path / "biz-web-wt"
    subprocess.run(["git", "worktree", "add", "-q", str(wt), "-b", "feat/e2e"], cwd=repo, check=True)
    (wt / ".gitignore").write_text(
        (wt / ".gitignore").read_text(encoding="utf-8") + "node_modules/\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", ".gitignore"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "ignore node_modules"], cwd=wt, check=True)

    scope_dir = wt / "node_modules" / "@company"
    scope_dir.mkdir(parents=True)
    (scope_dir / "e2e-core").symlink_to(E2E_CORE_ROOT)

    # 3. Start local HTTP server and execute af-e2e run from the worktree with isolated output/cache
    server = HTTPServer(("127.0.0.1", 0), _HealthHandler)
    port = server.server_address[1]
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    out_dir = tmp_path / "agentforge-data" / "REQ-042" / "e2e" / "run-001"
    cache_dir = tmp_path / "agentforge-data" / "cache"
    env = {
        **os.environ,
        "E2E_BASE_URL": f"http://127.0.0.1:{port}",
        "E2E_OUTPUT_DIR": str(out_dir),
        "E2E_CACHE_DIR": str(cache_dir),
        "E2E_RUN_ID": "run-001",
        "E2E_REQUIREMENT_ID": "REQ-042",
        "E2E_VIDEO": "off",
    }
    env.pop("OPENAI_API_KEY", None)

    try:
        proc = subprocess.run(
            [
                node_bin,
                str(cli_js),
                "run",
                "--scope",
                "p0",
                "--nodes-module",
                "e2e/nodes/index.mjs",
            ],
            cwd=wt,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"

        # 4. Assert summary.json exists in external E2E_OUTPUT_DIR and passed
        summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
        assert summary["schema_version"] == "1.0"
        assert summary["browser_launched"] is False
        assert summary["counts"]["passed"] == 1
        assert summary["cases"][0]["case_id"] == "SMOKE-HEALTH-API"

        # 5. Assert Git worktree remains 100% clean
        git_status = subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=wt, text=True
        ).strip()
        assert git_status == ""
    finally:
        server.shutdown()
        server.server_close()
