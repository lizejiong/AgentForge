"""Unit test fixtures for the independent Runner installation."""

import sys
from pathlib import Path

import pytest


@pytest.fixture
def fake_runner_installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def resolve():
        executable = next(tmp_path.rglob("af-e2e"), None)
        if executable is None:
            raise FileNotFoundError("Fixture Runner not installed")
        return [sys.executable, str(executable), "run"], None

    monkeypatch.setattr("agentforge.e2e.runner.resolve_runner", resolve)
