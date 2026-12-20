"""Compact views of structured verification evidence for audit prompts."""

from agentforge.contracts.verify import FindingsArtifact, TestReportArtifact


def _format_compact_findings_for_audit(findings_art: FindingsArtifact) -> str:
    if not findings_art.findings:
        return f"summary: {findings_art.summary or '无发现问题'}\nblocking_findings: []\nminor_advisories: []"
    blocking_lines: list[str] = []
    minor_lines: list[str] = []
    for f in findings_art.findings:
        waiver = f" | 已豁免: {f.waiver_reason}" if f.waiver_reason else ""
        entry = f"- {f.id} [{f.severity}] status={f.status} file={f.file}: {f.title}{waiver}"
        if f.severity == "Minor":
            minor_lines.append(entry)
        else:
            blocking_lines.append(entry)
    lines = [f"summary: {findings_art.summary}"]
    if blocking_lines:
        lines.append("blocking_findings:")
        lines.extend(blocking_lines)
    else:
        lines.append("blocking_findings: []（无阻断级未关闭问题）")
    if minor_lines:
        lines.append("minor_advisories（以下为非阻断优化建议，不构成必选验收标准失败依据）:")
        lines.extend(minor_lines)
    return "\n".join(lines)


def _format_compact_test_evidence_for_audit(test_report: TestReportArtifact) -> str:
    s = test_report.summary
    lines = [
        f"parse_mode: {test_report.parse_mode}",
        f"command: {test_report.command}",
        f"exit_code: {test_report.exit_code}",
        f"e2e_status: {test_report.e2e_status}",
        f"summary: total={s.total}, passed={s.passed}, failed={s.failed}, skipped={s.skipped}",
    ]
    if test_report.cases:
        lines.append(f"cases ({len(test_report.cases)}):")
        for c in test_report.cases:
            suffix = f" ({c.name})" if c.name and c.name != c.id and not c.id.endswith(f"::{c.name}") else ""
            detail = f" | {c.assertion_summary[:200]}" if c.status != "passed" and c.assertion_summary else ""
            lines.append(f"- {c.id} | {c.status}{suffix}{detail}")
    else:
        lines.append("cases: []")
    if (test_report.parse_mode == "raw_output" or test_report.exit_code != 0) and test_report.redacted_excerpt:
        lines.append(f"redacted_excerpt:\n{test_report.redacted_excerpt}")
    if test_report.e2e_status == "Failed" and test_report.e2e_summary:
        lines.append(f"e2e_summary:\n{test_report.e2e_summary}")
    return "\n".join(lines)
