"""Deterministic command runner and tiered structured test evidence collector (TD §7.2)."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from junitparser import Error, Failure, JUnitXml, Skipped

from agentforge.config.loader import without_provider_credentials
from agentforge.config.schema import TestReportConfig
from agentforge.config.toolchains import apply_tools
from agentforge.contracts.base import ArtifactHeader, sha256_file
from agentforge.contracts.impl import CommandCheckResult
from agentforge.contracts.verify import TestCaseEvidence, TestReportArtifact, TestSummary
from agentforge.kernel import process
from agentforge.kernel.redactor import redact_text, truncate_excerpt
from agentforge.kernel.sandbox import (
    SandboxNetworkMode,
    apply_sandbox_cache_env,
    build_command_sandbox_spec,
    build_sanitized_command_env,
    resolve_sandbox_backend,
)


@dataclass
class RawCommandResult:
    command: str
    exit_code: int
    duration_ms: int
    stdout: str
    stderr: str
    timed_out: bool = False


async def run_command(
    argv: list[str],
    cwd: Path,
    timeout_sec: int = 600,
    env_extra: dict[str, str] | None = None,
    *,
    sanitize_env: bool = True,
    use_sandbox: bool = True,
    sandbox_writable_paths: Sequence[Path] = (),
    sandbox_readonly_paths: Sequence[Path] = (),
    sandbox_network: SandboxNetworkMode | None = None,
) -> RawCommandResult:
    """Execute a command in its own process group with optional sandbox and env whitelist."""
    if sanitize_env:
        env = build_sanitized_command_env(os.environ, env_extra)
        apply_tools(env)
    else:
        env = os.environ.copy()
        if env_extra:
            env.update(env_extra)
        env = without_provider_credentials(env)

    launch_argv = list(argv)
    if use_sandbox:
        backend = resolve_sandbox_backend()
        if backend.name != "off":
            if backend.name == "bwrap":
                apply_sandbox_cache_env(env)
            launch_argv = process.resolve_argv(launch_argv, env=env, cwd=cwd)
            spec = build_command_sandbox_spec(
                cwd,
                writable_paths=sandbox_writable_paths,
                readonly_paths=sandbox_readonly_paths,
                network_mode=sandbox_network,
            )
            launch_argv = backend.wrap_command(launch_argv, spec)

    start = time.monotonic()
    proc = await process.spawn(
        *launch_argv,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        close_fds=True,
    )

    timed_out = False
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        exit_code = proc.returncode if proc.returncode is not None else -1
    except asyncio.TimeoutError:
        timed_out = True
        try:
            process.signal_group(proc.pid, force=True)
        except ProcessLookupError:
            pass
        stdout_b, stderr_b = await proc.communicate()
        exit_code = 124

    except asyncio.CancelledError:
        process.signal_group(proc.pid, force=True)
        await proc.communicate()
        raise
    finally:
        process.release(proc.pid)

    duration_ms = int((time.monotonic() - start) * 1000)
    return RawCommandResult(
        command=shlex.join(argv),
        exit_code=exit_code,
        duration_ms=duration_ms,
        stdout=redact_text(stdout_b.decode("utf-8", errors="replace")),
        stderr=redact_text(stderr_b.decode("utf-8", errors="replace")),
        timed_out=timed_out,
    )


def _detect_direct_test_kind(tokens: list[str]) -> str | None:
    """Detect direct test runners that accept structured report flags."""
    if not tokens:
        return None

    first = Path(tokens[0]).stem.lower()
    if first == "pytest" or (first in ("python", "python3") and len(tokens) >= 3 and tokens[1] == "-m" and tokens[2] == "pytest"):
        return "pytest"
    if first == "go" and len(tokens) >= 2 and tokens[1] == "test":
        return "go_test"
    if first in ("npx", "pnpm", "yarn"):
        args = tokens[1:]
        if (first == "npx" and args[:1] == ["--no-install"]) or (first == "pnpm" and args[:1] == ["exec"]):
            args = args[1:]
        first = args[0] if args else ""
    if first in ("vitest", "jest"):
        return first
    return None


def parse_junit_xml(xml_path: Path) -> list[TestCaseEvidence]:
    """Parse JUnit XML file via junitparser into TestCaseEvidence list."""
    if not xml_path.is_file():
        return []
    try:
        xml = JUnitXml.fromfile(str(xml_path))
    except Exception:
        return []
    cases: list[TestCaseEvidence] = []

    def _collect_suite(suite) -> None:
        # junitparser may recompute *all* counters on access to a missing one.
        reported_failures = sum(int(suite._elem.get(key, 0)) for key in ("failures", "errors"))
        start = len(cases)
        for item in suite:
            if hasattr(item, "classname"):
                cid = f"{item.classname}::{item.name}" if item.classname else str(item.name)
                status = "passed"
                assertion_summary = "passed"
                if item.result:
                    results = item.result if isinstance(item.result, list) else [item.result]
                    first = next((r for r in results if isinstance(r, (Failure, Error))), results[0])
                    if isinstance(first, Failure):
                        status = "failed"
                        assertion_summary = redact_text(str(first.message or first.text or "failed"))[:300]
                    elif isinstance(first, Error):
                        status = "error"
                        assertion_summary = redact_text(str(first.message or first.text or "error"))[:300]
                    elif isinstance(first, Skipped):
                        status = "skipped"
                        assertion_summary = redact_text(str(first.message or "skipped"))[:300]
                dur_ms = int((item.time or 0.0) * 1000)
                cases.append(
                    TestCaseEvidence(
                        id=cid,
                        name=str(item.name),
                        status=status,
                        duration_ms=dur_ms,
                        file=str(item.classname) if item.classname else None,
                        assertion_summary=assertion_summary,
                    )
                )
            else:
                _collect_suite(item)

        # A failing suite with missing case details must never look like a green subset.
        if reported_failures and not any(c.status in ("failed", "error") for c in cases[start:]):
            raise ValueError("Incomplete JUnit failure details")

    try:
        _collect_suite(xml)
    except (TypeError, ValueError, OverflowError):
        return []
    return cases


def parse_go_test_json(stdout: str) -> list[TestCaseEvidence]:
    """Parse `go test -json` event stream into TestCaseEvidence list (~30 lines pure Python)."""
    cases: list[TestCaseEvidence] = []
    outputs: dict[tuple[str, str], list[str]] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        pkg = ev.get("Package", "")
        test = ev.get("Test")
        action = ev.get("Action")
        if not test:
            if action == "fail" and not any(c.file == pkg and c.status == "failed" for c in cases):
                # Package setup/build failed without an individual test event.
                cases.append(TestCaseEvidence(id=f"{pkg}::package", name=pkg or "package", status="error",
                                              file=pkg or None, assertion_summary="Go package failed"))
            continue
        key = (pkg, test)
        if action == "output":
            outputs.setdefault(key, []).append(str(ev.get("Output", "")))
        elif action in ("pass", "fail", "skip"):
            status_map = {"pass": "passed", "fail": "failed", "skip": "skipped"}
            elapsed_ms = int(float(ev.get("Elapsed", 0.0)) * 1000)
            snippet = "".join(outputs.get(key, []))
            cases.append(
                TestCaseEvidence(
                    id=f"{pkg}::{test}" if pkg else test,
                    name=test,
                    status=status_map[action],
                    duration_ms=elapsed_ms,
                    file=pkg or None,
                    assertion_summary=redact_text(snippet.strip())[:300] if action == "fail" else status_map[action],
                )
            )
    return cases


def parse_jest_json(json_path: Path) -> list[TestCaseEvidence]:
    """Parse native Jest `--json --outputFile` report into TestCaseEvidence list."""
    if not json_path.is_file():
        return []
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    cases: list[TestCaseEvidence] = []
    if not isinstance(data, dict) or not isinstance(data.get("testResults"), list):
        return []
    for suite in data["testResults"]:
        if not isinstance(suite, dict) or not isinstance(suite.get("assertionResults"), list):
            return []
        suite_file = suite.get("name")
        start = len(cases)
        for assertion in suite.get("assertionResults", []):
            if not isinstance(assertion, dict):
                return []
            full_name = assertion.get("fullName") or assertion.get("title") or "unknown"
            raw_status = assertion.get("status", "failed")
            if raw_status == "passed":
                status = "passed"
            elif raw_status in ("pending", "skipped", "disabled", "todo"):
                status = "skipped"
            else:
                status = "failed"
            failures = assertion.get("failureMessages") or []
            summary = redact_text(" | ".join(str(m) for m in failures))[:300] if failures else status
            cases.append(
                TestCaseEvidence(
                    id=f"{suite_file}::{full_name}" if suite_file else full_name,
                    name=full_name,
                    status=status,
                    duration_ms=int(assertion.get("duration") or 0),
                    file=suite_file,
                    assertion_summary=summary,
                )
            )
        if suite.get("status") == "failed" and not any(c.status == "failed" for c in cases[start:]):
            cases.append(TestCaseEvidence(id=f"{suite_file}::suite", name=suite_file or "suite", status="error",
                                          file=suite_file, assertion_summary="Jest suite failed"))
    if (data.get("success") is False or data.get("numFailedTests") or data.get("numFailedTestSuites")) and not any(
        c.status in ("failed", "error") for c in cases
    ):
        return []
    return cases


def summarize_cases(cases: list[TestCaseEvidence]) -> TestSummary:
    total = len(cases)
    passed = sum(1 for c in cases if c.status == "passed")
    failed = sum(1 for c in cases if c.status in ("failed", "error"))
    skipped = sum(1 for c in cases if c.status == "skipped")
    pass_rate = round((passed / total) * 100.0, 2) if total > 0 else 0.0
    return TestSummary(
        total=total,
        passed=passed,
        failed=failed,
        skipped=skipped,
        pass_rate=pass_rate,
    )


def _report_files(root: Path, path: Path, fmt: str) -> dict[Path, tuple]:
    """Reject escapes before granting sandbox access and again after the command."""
    if not path.is_relative_to(root) or ".." in path.parts or path == root:
        raise ValueError("测试报告须位于工作区内")
    relative = path.relative_to(root)
    if (any(c in str(relative) for c in "?[]") or "*" in str(relative.parent)
            or "**" in path.name or ("*" in path.name and (fmt != "junit" or path.suffix != ".xml"))):
        raise ValueError("仅 JUnit XML 文件名支持 *")
    if path.parent.resolve() != path.parent:
        raise ValueError("测试报告目录不能经过符号链接")
    paths = sorted(path.parent.glob(path.name)) if "*" in path.name else [path]
    stamps = {}
    for file in paths:
        if file.is_symlink() or file.resolve() != file:
            raise ValueError("测试报告不能是符号链接")
        if file.is_file():
            st = file.stat()
            stamps[file] = (st.st_mtime_ns, st.st_ctime_ns, st.st_ino, st.st_size, sha256_file(file))
    return stamps


class CommandRunner:
    """Runs deterministic project commands and collects tiered test evidence."""

    def __init__(self, timeout_sec: int = 600) -> None:
        self.timeout_sec = timeout_sec

    async def run_check(self, name: str, command: list[str], cwd: Path) -> CommandCheckResult:
        res = await run_command(command, cwd=cwd, timeout_sec=self.timeout_sec)
        combined = (res.stdout + ("\n" + res.stderr if res.stderr else "")).strip()
        return CommandCheckResult(
            name=name,
            command=res.command,
            exit_code=res.exit_code,
            passed=res.exit_code == 0 and not res.timed_out,
            duration_ms=res.duration_ms,
            excerpt=truncate_excerpt(combined, max_bytes=4096),
        )

    async def run_tests_with_evidence(
        self,
        run_id: str,
        verified_commit_sha: str,
        test_cmd: list[str],
        cwd: Path,
        report_cfg: TestReportConfig | None = None,
        e2e_cmd: list[str] | None = None,
    ) -> TestReportArtifact:
        """Tiered test evidence collection (TD §7.2):
        1. Explicit config format + output_path
        2. Whitelisted direct command (pytest, go test, vitest, jest)
        3. Verbatim fallback (`raw_output`)
        """
        cfg = report_cfg or TestReportConfig()
        parse_mode: str = "raw_output"
        cases: list[TestCaseEvidence] = []
        raw_res: RawCommandResult
        report_notice = ""

        with tempfile.TemporaryDirectory(prefix="af_test_report_") as tmpdir:
            tmp_path = Path(tmpdir)

            # Tier 1: Explicit config (must verify report file is freshly generated in THIS run)
            if cfg.format not in {"auto", "raw_output"} and cfg.output_path:
                root = cwd.resolve()
                out_file = root / cfg.output_path
                before = _report_files(root, out_file, cfg.format)
                out_file.parent.mkdir(parents=True, exist_ok=True)
                raw_res = await run_command(test_cmd, cwd=cwd, timeout_sec=self.timeout_sec,
                                            sandbox_writable_paths=(out_file.parent,))
                after = _report_files(root, out_file, cfg.format)
                fresh = [file for file, stamp in after.items() if before.get(file) != stamp]
                if not fresh:
                    report_notice = (
                        f"[AgentForge] 未检测到本轮新生成的测试报告文件（{cfg.output_path}），"
                        "已忽略旧报告并按缺少本轮用例证据处理。"
                    )
                elif cfg.format == "junit":
                    reports = [parse_junit_xml(file) for file in fresh]
                    if all(reports):
                        cases = [case for report in reports for case in report]
                    else:
                        report_notice = "[AgentForge] 本轮有 JUnit 报告为空或无法解析，无法确认完整证据。"
                elif cfg.format == "jest_json":
                    cases = parse_jest_json(fresh[0])
                elif cfg.format == "go_json":
                    cases = parse_go_test_json(fresh[0].read_text(encoding="utf-8", errors="ignore"))
                if cases:
                    parse_mode = f"explicit_{cfg.format}"
            else:
                # Tier 2: Whitelisted direct command
                direct_kind = _detect_direct_test_kind(test_cmd) if cfg.format == "auto" else None
                if direct_kind == "pytest" and not any(arg.startswith("--junitxml") for arg in test_cmd):
                    xml_out = tmp_path / "junit.xml"
                    aug_cmd = [*test_cmd, f"--junitxml={xml_out}"]
                    raw_res = await run_command(
                        aug_cmd, cwd=cwd, timeout_sec=self.timeout_sec, sandbox_writable_paths=(tmp_path,)
                    )
                    cases = parse_junit_xml(xml_out)
                    parse_mode = "pytest_junit" if cases else "raw_output"
                elif direct_kind == "go_test" and "-json" not in test_cmd:
                    aug_cmd = [*test_cmd, "-json"]
                    raw_res = await run_command(aug_cmd, cwd=cwd, timeout_sec=self.timeout_sec)
                    cases = parse_go_test_json(raw_res.stdout)
                    parse_mode = "go_json" if cases else "raw_output"
                elif direct_kind == "vitest" and not any(arg.startswith("--reporter") for arg in test_cmd):
                    xml_out = tmp_path / "vitest-junit.xml"
                    aug_cmd = [*test_cmd, "--reporter=junit", f"--outputFile={xml_out}"]
                    raw_res = await run_command(
                        aug_cmd, cwd=cwd, timeout_sec=self.timeout_sec, sandbox_writable_paths=(tmp_path,)
                    )
                    cases = parse_junit_xml(xml_out)
                    parse_mode = "vitest_junit" if cases else "raw_output"
                elif direct_kind == "jest" and "--json" not in test_cmd:
                    json_out = tmp_path / "jest.json"
                    aug_cmd = [*test_cmd, "--json", f"--outputFile={json_out}"]
                    raw_res = await run_command(
                        aug_cmd, cwd=cwd, timeout_sec=self.timeout_sec, sandbox_writable_paths=(tmp_path,)
                    )
                    cases = parse_jest_json(json_out)
                    parse_mode = "jest_json" if cases else "raw_output"
                else:
                    # Tier 3: Verbatim raw_output
                    raw_res = await run_command(test_cmd, cwd=cwd, timeout_sec=self.timeout_sec)
                    parse_mode = "raw_output"

        combined = (raw_res.stdout + ("\n" + raw_res.stderr if raw_res.stderr else "")).strip()
        if report_notice:
            combined = f"{report_notice}\n{combined}".strip()
        summary = summarize_cases(cases)

        e2e_status = "NotApplicable"
        e2e_summary = ""
        if e2e_cmd:
            e2e_res = await run_command(
                e2e_cmd, cwd=cwd, timeout_sec=self.timeout_sec, sandbox_network="host"
            )
            e2e_status = "Passed" if (e2e_res.exit_code == 0 and not e2e_res.timed_out) else "Failed"
            e2e_combined = (e2e_res.stdout + ("\n" + e2e_res.stderr if e2e_res.stderr else "")).strip()
            e2e_summary = truncate_excerpt(e2e_combined, max_bytes=2048)

        return TestReportArtifact(
            header=ArtifactHeader(
                artifact_id="TEST-001",
                artifact_type="test_report",
                run_id=run_id,
                stage="stage3",
                status="frozen",
                producer="engine:command_runner",
            ),
            verified_commit_sha=verified_commit_sha,
            command=shlex.join(test_cmd),
            exit_code=raw_res.exit_code,
            duration_ms=raw_res.duration_ms,
            parse_mode=parse_mode,  # type: ignore[arg-type]
            summary=summary,
            cases=cases,
            redacted_excerpt=truncate_excerpt(combined, max_bytes=4096),
            e2e_status=e2e_status,  # type: ignore[arg-type]
            e2e_summary=e2e_summary,
        )
