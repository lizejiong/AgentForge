"""Validate native test reports before converting them into acceptance evidence."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from junitparser import Error, Failure, JUnitXml, Skipped, TestCase

from agentforge.contracts.verify import TestCaseEvidence
from agentforge.kernel.redactor import redact_text


def _junit_case(element) -> TestCaseEvidence:
    item = TestCase.fromelem(element)
    if not item.name or not item.name.strip():
        raise ValueError("Missing JUnit case name")
    marker = element.get("status", "").lower()
    result = element.get("result", "").lower()
    results = item.result
    failure = next((r for r in results if isinstance(r, (Failure, Error))), None)
    skipped = next((r for r in results if isinstance(r, Skipped)), None)
    if failure is not None:
        status = "failed" if isinstance(failure, Failure) else "error"
    elif marker in {"failed", "failure", "error"} or result in {"failed", "failure", "error"}:
        status = "failed"
    elif skipped is not None or marker in {"skipped", "notrun", "disabled"} or result in {"skipped", "suppressed"}:
        status = "skipped"
    else:
        status = "passed"
    detail = failure if failure is not None else skipped
    message = (detail.message or detail.text) if detail is not None else None
    return TestCaseEvidence(
        id=f"{item.classname}::{item.name}" if item.classname else item.name,
        name=item.name, status=status, duration_ms=int((item.time or 0.0) * 1000),
        file=item.classname or None, assertion_summary=redact_text(str(message or status))[:300],
    )


def _junit_suite(element) -> list[TestCaseEvidence]:
    cases = []
    for child in element:
        if child.tag == "testcase":
            cases.append(_junit_case(child))
        elif child.tag == "testsuite":
            cases.extend(_junit_suite(child))

    # Read the producer's counts directly. junitparser can recalculate them on access.
    counts = Counter(case.status for case in cases)
    expected = {"tests": len(cases), "failures": counts["failed"], "errors": counts["error"]}
    for key, actual in expected.items():
        if key in element.attrib and int(element.get(key)) != actual:
            raise ValueError(f"Inconsistent JUnit {key}")
    disabled = int(element.get("disabled", 0))
    if not 0 <= disabled <= counts["skipped"]:
        raise ValueError("Inconsistent JUnit disabled count")
    if "skipped" in element.attrib:
        # Producers may report disabled cases separately or include them in skipped.
        if int(element.get("skipped")) not in {counts["skipped"], counts["skipped"] - disabled}:
            raise ValueError("Inconsistent JUnit skipped count")
    return cases


def parse_junit_reports(paths: list[Path]) -> list[TestCaseEvidence]:
    """A valid empty suite contributes zero cases. Any broken file invalidates the batch."""
    cases = []
    for path in paths:
        try:
            xml = JUnitXml.fromfile(str(path))
        except Exception:
            return []
        try:
            cases.extend(_junit_suite(xml._elem))
        except (TypeError, ValueError, OverflowError, RecursionError):
            return []
    return cases


def parse_junit_xml(xml_path: Path) -> list[TestCaseEvidence]:
    return parse_junit_reports([xml_path])


def parse_go_test_json(stdout: str) -> list[TestCaseEvidence]:
    """Accept complete test events and require a terminal event for every started run."""
    cases = []
    pending = set()
    outputs: dict[tuple[str, str], list[str]] = {}
    statuses = {"pass": "passed", "fail": "failed", "skip": "skipped"}
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(event, dict):
            return []
        pkg, test, action = event.get("Package", ""), event.get("Test", ""), event.get("Action")
        if not isinstance(pkg, str) or not isinstance(test, str) or not isinstance(action, str):
            return []
        key = (pkg, test)
        if action in ("start", "run"):
            if key in pending or (action == "run" and not test):
                return []
            pending.add(key)
        elif action == "output":
            if test:
                outputs.setdefault(key, []).append(str(event.get("Output", "")))
        elif action in statuses:
            pending.discard(key)
            if not test:
                if action == "fail" and not any(c.file == pkg and c.status == "failed" for c in cases):
                    cases.append(TestCaseEvidence(id=f"{pkg}::package", name=pkg or "package", status="error",
                                                  file=pkg or None, assertion_summary="Go package failed"))
                continue
            try:
                elapsed = int(float(event.get("Elapsed", 0)) * 1000)
            except (ValueError, TypeError, OverflowError):
                return []
            snippet = "".join(outputs.pop(key, []))
            cases.append(TestCaseEvidence(
                id=f"{pkg}::{test}" if pkg else test, name=test, status=statuses[action],
                duration_ms=elapsed, file=pkg or None,
                assertion_summary=redact_text(snippet.strip())[:300] if action == "fail" else statuses[action],
            ))
        elif action not in {"pause", "cont", "bench", "build-output"}:
            return []
    return [] if pending else cases


def parse_jest_json(json_path: Path) -> list[TestCaseEvidence]:
    """Parse native Jest `--json --outputFile` report into TestCaseEvidence list."""
    if not json_path.is_file():
        return []
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []

    cases: list[TestCaseEvidence] = []
    if not isinstance(data, dict) or not isinstance(data.get("testResults"), list):
        return []
    counts = Counter()
    for suite in data["testResults"]:
        if not isinstance(suite, dict) or not isinstance(suite.get("assertionResults"), list):
            return []
        suite_file = suite.get("name")
        if suite_file is not None and not isinstance(suite_file, str):
            return []
        start = len(cases)
        for assertion in suite.get("assertionResults", []):
            if not isinstance(assertion, dict):
                return []
            full_name = assertion.get("fullName") or assertion.get("title")
            raw_status = assertion.get("status", "failed")
            if raw_status == "passed":
                status = "passed"
            elif raw_status in ("pending", "skipped", "disabled", "todo"):
                status = "skipped"
            else:
                status = "failed"
            counts["todo" if raw_status == "todo" else status] += 1
            duration = assertion.get("duration") or 0
            failures = assertion.get("failureMessages") or []
            if not isinstance(duration, int) or not isinstance(full_name, str) or not isinstance(failures, list):
                return []
            summary = redact_text(" | ".join(str(m) for m in failures))[:300] if failures else status
            cases.append(
                TestCaseEvidence(
                    id=f"{suite_file}::{full_name}" if suite_file else full_name,
                    name=full_name,
                    status=status,
                    duration_ms=duration,
                    file=suite_file,
                    assertion_summary=summary,
                )
            )
        if suite.get("status") == "failed" and not any(c.status == "failed" for c in cases[start:]):
            cases.append(TestCaseEvidence(id=f"{suite_file}::suite", name=suite_file or "suite", status="error",
                                          file=suite_file, assertion_summary="Jest suite failed"))
    expected = {
        "numTotalTestSuites": len(data["testResults"]),
        "numTotalTests": sum(counts.values()), "numPassedTests": counts["passed"],
        "numFailedTests": counts["failed"], "numPendingTests": counts["skipped"], "numTodoTests": counts["todo"],
    }
    if any(key in data and (type(data[key]) is not int or data[key] != count) for key, count in expected.items()):
        return []
    if (data.get("success") is False or data.get("numFailedTests") or data.get("numFailedTestSuites")) and not any(
        c.status in ("failed", "error") for c in cases
    ):
        return []
    return cases
