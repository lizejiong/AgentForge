import asyncio
import os
import sys
from pathlib import Path

import pytest

from agentforge.adapters.runner import _agent_command
from agentforge.config.build_profile import BuildProfile
from agentforge.config.schema import TestReportConfig as ReportConfig
from agentforge.config.toolchains import async_tool_scope, inventory, resolve_tools, tool_scope
from agentforge.kernel.command_runner import CommandRunner, run_command


@pytest.mark.skipif(os.name == "nt", reason="POSIX test executables")
async def test_concurrent_toolchains_and_drift(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AGENTFORGE_TOOLCHAINS_ROOT", str(tmp_path))
    original = os.environ.copy()
    for name in ("17", "21"):
        for kind, programs in {"jdk": ["java", "javac"], "node": ["node", "npm"]}.items():
            directory = tmp_path / kind / name / "bin"
            directory.mkdir(parents=True)
            for program in programs:
                binary = directory / program
                binary.write_text(f"#!/bin/sh\necho {name}.0.1\n")
                binary.chmod(0o755)
    assert inventory()["jdk"] == ["17", "21"]

    async def check(name):
        selection = {"jdk": name, "node": name}
        versions = resolve_tools(selection)
        async with async_tool_scope(selection, versions):
            for command in ("java", "node"):
                result = await run_command([command, "--version"], tmp_path, use_sandbox=False)
                assert result.stdout.strip() == name + ".0.1"
        return versions

    first, _ = await asyncio.gather(check("17"), check("21"))
    assert os.environ == original
    platform = tmp_path / "platform"
    platform.mkdir()
    for binary in ("node", "cli"):
        program = platform / binary
        program.write_text("#!/usr/bin/env node\n")
        program.chmod(0o755)
    env = {"PATH": str(platform)}
    with tool_scope({"jdk": "17", "node": "17"}, first):
        assert _agent_command(["cli"], env, tmp_path) == [str(platform / "node"), str(platform / "cli")]
        assert env["JAVA_HOME"] == str(tmp_path / "jdk/17")
        assert env["PATH"].split(os.pathsep)[0] == str(tmp_path / "node/17/bin")
    (tmp_path / "jdk/17/bin/java").write_text("#!/bin/sh\necho 17.0.2\n")
    with pytest.raises(ValueError, match="发生变化"), tool_scope({"jdk": "17", "node": "17"}, first):
        pytest.fail("should not run with replaced tools")
    with pytest.raises(ValueError):
        resolve_tools({"node": "../other"})
    (tmp_path / "node/21/bin/npm").unlink()
    assert inventory()["node"] == ["17"]


async def test_fresh_junit_reports_and_workspace_boundary(tmp_path: Path):
    runner = CommandRunner(timeout_sec=20)
    config = ReportConfig(format="junit", output_path="reports/TEST-*.xml")
    root = tmp_path / "repo"
    reports = root / "reports"
    reports.mkdir(parents=True)
    xml = '<testsuite tests="1"><testcase name="case"/></testsuite>'
    stale = reports / "TEST-old.xml"
    stale.write_text(xml)
    script = f"from pathlib import Path; [Path('reports/TEST-'+n+'.xml').write_text({xml!r}) for n in ('x','y')]"

    async def run(code, cfg=config):
        return await runner.run_tests_with_evidence("run_test", "a"*40, [sys.executable, "-c", code], root, report_cfg=cfg)

    result = await run(script)
    assert result.parse_mode == "explicit_junit" and len(result.cases) == 2
    assert stale.read_text() == xml
    assert not (await run("pass")).cases
    assert not (await run(script + "; Path('reports/TEST-bad.xml').write_text('bad')")).cases
    with pytest.raises(ValueError):
        await run("pass", ReportConfig(format="junit", output_path="../escape.xml"))
    if os.name != "nt":
        (reports / "TEST-link.xml").symlink_to(stale)
        with pytest.raises(ValueError):
            await run("pass")


@pytest.mark.parametrize("path", ["../test.xml", "/test.xml", "a/*/x.xml", "C:\\test.xml", "**.xml"])
def test_invalid_manual_report_path(path):
    with pytest.raises(ValueError):
        BuildProfile(test=["pytest"], test_report=ReportConfig(format="junit", output_path=path))


@pytest.mark.parametrize("launcher", [["npx", "--no-install"], ["pnpm", "exec"], ["yarn"]])
@pytest.mark.parametrize("runner", ["vitest", "jest"])
async def test_web_runner_presets_collect_structured_evidence(tmp_path, monkeypatch, launcher, runner):
    import json

    from agentforge.kernel import command_runner

    async def fake_command(argv, **kwargs):
        assert argv[:len(launcher)] == launcher
        if runner == "vitest":
            assert "--reporter=junit" in argv
            Path(argv[-1].split("=", 1)[1]).write_text('<testsuite><testcase name="orders"/></testsuite>')
        else:
            assert "--json" in argv
            Path(argv[-1].split("=", 1)[1]).write_text(json.dumps({
                "testResults": [{"assertionResults": [{"title": "orders", "status": "passed"}]}],
            }))
        return command_runner.RawCommandResult(command="test", exit_code=0, duration_ms=10,
                                                stdout="", stderr="", timed_out=False)

    monkeypatch.setattr(command_runner, "run_command", fake_command)
    command = [*launcher, runner, "run" if runner == "vitest" else "--ci"]
    result = await CommandRunner().run_tests_with_evidence("run_tests", "a"*40, command, tmp_path)
    assert result.summary.passed == 1 and result.parse_mode == f"{runner}_{'junit' if runner == 'vitest' else 'json'}"


@pytest.mark.parametrize("managed", [False, True])
def test_web_script_requires_report_only_for_writable_repositories(tmp_path, managed):
    from agentforge.requirements._builds import freeze_builds, repo_readiness, suggested_profile
    from agentforge.requirements._preflight import check_profile
    from agentforge.requirements.models import Candidate, Repository
    from tests.integration.helpers import git_command

    git_command(tmp_path, "init", "-b", "main")
    (tmp_path / "package.json").write_text('{"scripts":{"test":"vitest run"},"devDependencies":{"vitest":"^2"}}')
    git_command(tmp_path, "add", "package.json")
    git_command(tmp_path, "commit", "-m", "frontend")
    sha = git_command(tmp_path, "rev-parse", "HEAD").strip()
    git_command(tmp_path, "update-ref", "refs/remotes/origin/main", sha)
    repo = Repository(repo_id="web", path=tmp_path, base_ref="main",
                      source_mode="managed" if managed else "local", managed_repo_id="web" if managed else None)
    candidate = Candidate(**repo.model_dump(exclude={"build_profile"}), base_commit_sha=sha, role="reference")
    readiness = repo_readiness(repo)
    assert not readiness["ready"] and "Vitest" in readiness["warning"]
    profile = suggested_profile(repo, sha)
    assert profile.test == ["npm", "test"]
    with pytest.raises(ValueError, match="Vitest"):
        check_profile(repo, profile)
    freeze_builds({"web": repo}, [candidate])
    candidate.role = "write"
    with pytest.raises(ValueError, match="Vitest"):
        freeze_builds({"web": repo}, [candidate])

    profile.test_report = ReportConfig(format="junit", output_path="reports/test.xml")
    repo.build_profile = profile
    assert repo_readiness(repo)["ready"]
    assert freeze_builds({"web": repo}, [candidate])["web"].project.test == ["npm", "test"]
