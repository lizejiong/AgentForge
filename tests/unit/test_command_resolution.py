"""The launcher and command diagnostics agree on executable entry points."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agentforge.adapters.agy import AgyAdapter
from agentforge.adapters.claude_code import ClaudeCodeAdapter
from agentforge.adapters.codex import CodexAdapter
from agentforge.cli.app import app
from agentforge.control.doctor import runtime_diagnostic
from agentforge.kernel.process import UnsupportedCommandError, resolve_argv


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink and relative PATH")
def test_resolve_argv_uses_the_launch_cwd_and_preserves_executable_link(tmp_path: Path) -> None:
    tools = tmp_path / "bin with space"
    tools.mkdir()
    entry = tools / "python"
    entry.symlink_to(sys.executable)
    values = ['"hello"', "a&b", "%PATH%", ""]
    expected = [str(entry), *values]
    assert resolve_argv(["python", *values], env={"PATH": tools.name}, cwd=tmp_path) == expected
    assert resolve_argv([f"./{tools.name}/python", *values], cwd=tmp_path) == expected


@pytest.mark.skipif(os.name != "nt", reason="native Windows command lookup")
@pytest.mark.parametrize(("name", "marker"), [("pnpm", "pnpm-lock.yaml"), ("yarn", "yarn.lock"), ("mvn", "pom.xml")])
def test_windows_init_and_doctor_report_detected_batch_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, marker: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    tools = tmp_path / "bin"
    tools.mkdir()
    if name != "mvn":
        (repo / "package.json").write_text('{"scripts":{"build":"build","test":"test"}}', encoding="utf-8")
    (repo / marker).touch()
    shim = tools / f"{name}.cmd"
    shim.write_text("@exit /b 0\n", encoding="ascii")
    monkeypatch.setenv("PATH", str(tools))
    with pytest.raises(UnsupportedCommandError, match=rf"(?i){name}\.cmd"):
        resolve_argv([name], cwd=repo)

    monkeypatch.setenv("COLUMNS", "220")
    result = CliRunner().invoke(app, ["init", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    assert "project.test" in result.output and shim.name.casefold() in result.output.casefold()

    runtime = runtime_diagnostic(repo)
    assert "project.test" not in runtime.missing_commands
    assert shim.name.casefold() in runtime.unsupported_commands["project.test"].casefold()
    assert shim.name.casefold() in runtime.unsupported_commands["project.build"].casefold()


@pytest.mark.skipif(os.name != "nt", reason="native Windows command lookup")
@pytest.mark.parametrize(("adapter_type", "program"), [
    (CodexAdapter, "codex"),
    (ClaudeCodeAdapter, "claude"),
    (AgyAdapter, "agy"),
])
async def test_windows_agent_probes_report_unsupported_batch_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter_type: type, program: str,
) -> None:
    shim = tmp_path / f"{program}.cmd"
    shim.write_text("@exit /b 0\n", encoding="ascii")
    monkeypatch.setenv("PATH", str(tmp_path))
    caps = await adapter_type().detect_capabilities()
    assert not caps.installed and not caps.authenticated
    assert caps.cli_version == "unsupported-entrypoint"
    assert shim.name.casefold() in caps.auth_detail.casefold()

    shim.unlink()
    caps = await adapter_type().detect_capabilities()
    assert not caps.installed
    assert caps.cli_version == "not-installed"
