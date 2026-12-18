"""Integration test for Batch 1D/1E: af e2e init + real Phase 1 local install + real yarn/npm CLI execution."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

from agentforge.e2e.scaffold import install_local_e2e_core, scaffold_e2e_repo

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


@pytest.mark.skipif(_find_node22_dir() is None, reason="Node >=22.19.0 not available")
def test_scaffolded_repo_real_local_install_and_yarn_npm_scripts_in_clean_worktree(
    tmp_path: Path,
) -> None:
    node_dir = _find_node22_dir()
    assert node_dir is not None
    bin_js = E2E_CORE_ROOT / "dist" / "src" / "bin.js"
    if not bin_js.exists():
        pytest.skip("packages/e2e-core/dist/src/bin.js not built")

    # 1. Initialize a brand-new business Git repo and run `af e2e init`
    repo = tmp_path / "biz-web"
    repo.mkdir()
    (repo / "package.json").write_text(
        json.dumps({"name": "biz-web", "private": True, "type": "module"}, indent=2) + "\n",
        encoding="utf-8",
    )
    (repo / "yarn.lock").write_text("", encoding="utf-8")

    res = scaffold_e2e_repo(repo, core_spec="^0.1.0")
    assert res.package_manager == "yarn"

    # Verify committed package.json has NO developer machine absolute path and includes e2e:spec
    pkg_text = (repo / "package.json").read_text(encoding="utf-8")
    assert str(E2E_CORE_ROOT) not in pkg_text
    assert '"@company/e2e-core": "^0.1.0"' in pkg_text
    assert '"e2e:spec": "af-e2e spec --nodes-module e2e/nodes/index.mjs"' in pkg_text

    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init biz-web"], cwd=repo, check=True)

    # 2. Create a clean Git worktree and run real Phase 1 `af e2e install-local`
    wt = tmp_path / "biz-web-wt"
    subprocess.run(["git", "worktree", "add", "-q", str(wt), "-b", "feat/e2e"], cwd=repo, check=True)
    (wt / ".gitignore").write_text(
        (wt / ".gitignore").read_text(encoding="utf-8") + "node_modules/\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", ".gitignore"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "ignore node_modules"], cwd=wt, check=True)

    path_env = f"{node_dir}:{os.environ.get('PATH', '')}"
    prev_path = os.environ.get("PATH")
    os.environ["PATH"] = path_env
    try:
        install_res = install_local_e2e_core(wt, core_dir=E2E_CORE_ROOT)
    finally:
        if prev_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = prev_path

    assert install_res.bin_path.exists()
    assert install_res.bin_path.is_symlink()

    # Verify install-local did NOT mutate committed package.json or yarn.lock
    git_status_after_install = subprocess.check_output(
        ["git", "status", "--porcelain"], cwd=wt, text=True
    ).strip()
    assert git_status_after_install == ""

    # 3. Start local HTTP server and execute REAL yarn & npm scripts via node_modules/.bin/af-e2e
    server = HTTPServer(("127.0.0.1", 0), _HealthHandler)
    port = server.server_address[1]
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    out_dir = tmp_path / "agentforge-data" / "REQ-042" / "e2e" / "run-001"
    cache_dir = tmp_path / "agentforge-data" / "cache"
    spec_out_dir = tmp_path / "agentforge-data" / "specs-out"
    env = {
        **os.environ,
        "PATH": path_env,
        "E2E_BASE_URL": f"http://127.0.0.1:{port}",
        "E2E_OUTPUT_DIR": str(out_dir),
        "E2E_CACHE_DIR": str(cache_dir),
        "E2E_RUN_ID": "run-001",
        "E2E_REQUIREMENT_ID": "REQ-042",
        "E2E_VIDEO": "off",
    }
    env.pop("OPENAI_API_KEY", None)

    try:
        # 3a. Real `npm run e2e:preflight` via node_modules/.bin/af-e2e
        npm_preflight = subprocess.run(
            ["npm", "run", "e2e:preflight"],
            cwd=wt,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert npm_preflight.returncode == 0, f"stdout={npm_preflight.stdout}\nstderr={npm_preflight.stderr}"
        assert '"ok": true' in npm_preflight.stdout

        # 3b. Real `yarn run e2e:spec` via node_modules/.bin/af-e2e (outputting to external dir to keep worktree clean)
        yarn_bin = shutil.which("yarn", path=path_env)
        pm_cmd = [yarn_bin, "run"] if yarn_bin else ["npm", "run"]
        spec_proc = subprocess.run(
            [
                *pm_cmd,
                "e2e:spec",
                "--",
                "--out-md",
                str(spec_out_dir / "midscene-node-spec.md"),
                "--out-json",
                str(spec_out_dir / "midscene-node-spec.json"),
            ],
            cwd=wt,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert spec_proc.returncode == 0, f"stdout={spec_proc.stdout}\nstderr={spec_proc.stderr}"
        spec_json = json.loads((spec_out_dir / "midscene-node-spec.json").read_text(encoding="utf-8"))
        assert spec_json["schema_version"] == "1.0"
        assert any(n["name"] == "app.healthCheck" for n in spec_json["custom_nodes"])
        assert (spec_out_dir / "midscene-node-spec.md").is_file()

        # 3c. Real `yarn run test:e2e:p0` (or npm) via node_modules/.bin/af-e2e
        run_proc = subprocess.run(
            [*pm_cmd, "test:e2e:p0"],
            cwd=wt,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert run_proc.returncode == 0, f"stdout={run_proc.stdout}\nstderr={run_proc.stderr}"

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


@pytest.mark.skipif(_find_node22_dir() is None, reason="Node >=22.19.0 not available")
def test_install_local_preserves_existing_react_yarn_project_and_subsequent_installs(
    tmp_path: Path,
) -> None:
    node_dir = _find_node22_dir()
    assert node_dir is not None
    bin_js = E2E_CORE_ROOT / "dist" / "src" / "bin.js"
    if not bin_js.exists():
        pytest.skip("packages/e2e-core/dist/src/bin.js not built")

    path_env = f"{node_dir}:{os.environ.get('PATH', '')}"
    yarn_bin = shutil.which("yarn", path=path_env)
    npm_bin = shutil.which("npm", path=path_env)
    assert npm_bin is not None

    # 1. Existing React + Yarn project with pre-installed node_modules
    repo = tmp_path / "react-yarn-app"
    (repo / "node_modules" / "react").mkdir(parents=True)
    (repo / "node_modules" / "vite").mkdir(parents=True)
    (repo / "node_modules" / "react" / "package.json").write_text(
        json.dumps({"name": "react", "version": "18.3.1", "main": "index.js"}),
        encoding="utf-8",
    )
    (repo / "node_modules" / "react" / "index.js").write_text(
        "module.exports = { version: '18.3.1' };\n",
        encoding="utf-8",
    )
    (repo / "node_modules" / "vite" / "package.json").write_text(
        json.dumps({"name": "vite", "version": "5.4.0", "main": "index.js"}),
        encoding="utf-8",
    )
    (repo / "node_modules" / "vite" / "index.js").write_text(
        "module.exports = { version: '5.4.0' };\n",
        encoding="utf-8",
    )
    (repo / "package.json").write_text(
        json.dumps(
            {
                "name": "react-yarn-app",
                "private": True,
                "scripts": {
                    "build": "node -e \"const r=require('react'); const v=require('vite'); console.log('REACT_OK', r.version, v.version)\"",
                },
                "dependencies": {"react": "^18.3.1"},
                "devDependencies": {"vite": "^5.4.0"},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / "yarn.lock").write_text("# yarn lockfile v1\n", encoding="utf-8")

    scaffold_e2e_repo(repo, core_spec="^0.1.0")

    prev_path = os.environ.get("PATH")
    os.environ["PATH"] = path_env
    try:
        # Run install_local_e2e_core twice to verify repeatability
        first = install_local_e2e_core(repo, core_dir=E2E_CORE_ROOT)
        second = install_local_e2e_core(repo, core_dir=E2E_CORE_ROOT)
        assert first.bin_path.exists()
        assert second.bin_path.exists()
    finally:
        if prev_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = prev_path

    env = {**os.environ, "PATH": path_env}
    pm_cmd = [yarn_bin, "run"] if yarn_bin else [npm_bin, "run"]

    # 2. Existing React build still works
    build_proc = subprocess.run(
        [*pm_cmd, "build"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_proc.returncode == 0, f"stdout={build_proc.stdout}\nstderr={build_proc.stderr}"
    assert "REACT_OK 18.3.1 5.4.0" in build_proc.stdout

    # 3. Subsequent local package install does not break e2e-core or React build
    extra_pkg = tmp_path / "extra-helper"
    extra_pkg.mkdir()
    (extra_pkg / "package.json").write_text(
        json.dumps({"name": "extra-helper", "version": "1.0.0", "main": "index.js"}),
        encoding="utf-8",
    )
    (extra_pkg / "index.js").write_text("module.exports = { ok: true };\n", encoding="utf-8")
    pack_proc = subprocess.run(
        [npm_bin, "pack", "--pack-destination", str(tmp_path)],
        cwd=extra_pkg,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    extra_tgz = tmp_path / pack_proc.stdout.strip().splitlines()[-1]
    subprocess.run(
        [npm_bin, "install", "--no-save", "--no-package-lock", "--prefer-offline", str(extra_tgz)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    assert (repo / "node_modules" / "react" / "index.js").is_file()
    assert (repo / "node_modules" / "extra-helper" / "index.js").is_file()
    assert (repo / "node_modules" / ".bin" / "af-e2e").exists()

    build_after = subprocess.run(
        [*pm_cmd, "build"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_after.returncode == 0
    assert "REACT_OK 18.3.1 5.4.0" in build_after.stdout

    spec_after = subprocess.run(
        [*pm_cmd, "e2e:spec"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert spec_after.returncode == 0, f"stdout={spec_after.stdout}\nstderr={spec_after.stderr}"
    assert (repo / "e2e" / "midscene-node-spec.json").is_file()
