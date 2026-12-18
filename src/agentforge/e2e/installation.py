"""Resolve and prepare the E2E Runner bundled with the AgentForge checkout."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from agentforge.e2e.models import E2eRuntimeVersions
from agentforge.kernel.process import resolve_argv


def runner_directory() -> Path:
    configured = os.environ.get("AGENTFORGE_E2E_RUNNER")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parents[3] / "packages" / "e2e-core"


def resolve_runner() -> tuple[list[str], E2eRuntimeVersions]:
    root = runner_directory()
    entry = root / "dist" / "src" / "bin.js"
    node = shutil.which("node")
    if not node:
        raise FileNotFoundError("E2E Runner requires Node.js >=22.19.0 on PATH.")
    if not entry.is_file():
        raise FileNotFoundError(f"E2E Runner entry missing at {entry}. Run af e2e setup.")
    try:
        lock = json.loads((root / "package-lock.json").read_text(encoding="utf-8"))["packages"]
        metadata = json.loads(
            (root / "node_modules" / "playwright-core" / "browsers.json").read_text(encoding="utf-8")
        )
        browser = next(x for x in metadata["browsers"] if x["name"] == "chromium")
        versions = E2eRuntimeVersions(
            runner=lock[""]["version"],
            playwright=lock["node_modules/playwright-core"]["version"],
            browser=browser["browserVersion"],
            browser_revision=browser["revision"],
        )
    except (OSError, ValueError, KeyError, StopIteration) as exc:
        raise RuntimeError(f"E2E Runner installation incomplete at {root}. Run af e2e setup.") from exc
    return [str(Path(node).resolve()), str(entry), "run"], versions


def setup_runner(*, with_browser: bool) -> Path:
    root = runner_directory()
    if not (root / "package-lock.json").is_file():
        raise FileNotFoundError(f"Runner checkout not found at {root}. Set AGENTFORGE_E2E_RUNNER.")
    for argv in (["npm", "ci", "--no-audit", "--no-fund"], ["npm", "run", "build"]):
        subprocess.run(resolve_argv(argv), cwd=root, check=True)
    command, _ = resolve_runner()
    if with_browser:
        cli = root / "node_modules" / "playwright-core" / "cli.js"
        subprocess.run([command[0], str(cli), "install", "chromium"], cwd=root, check=True)
    return root
