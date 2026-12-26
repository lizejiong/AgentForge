"""Test evidence required for automatic acceptance, including previously archived runs."""

from pathlib import Path

import yaml

from agentforge.contracts.verify import TestReportArtifact
from agentforge.kernel.command_runner import summarize_cases
from agentforge.kernel.gates import check_report_validity
from agentforge.kernel.git_manager import GitError, GitManager


def evidence_blockers(report: TestReportArtifact) -> list[str]:
    """Evaluate the whole suite independently of the ACs selected by the auditor."""
    if report.parse_mode == "not_configured":
        return ["未执行自动化测试（未配置 project.test 测试命令）"]
    reasons = []
    if report.exit_code != 0:
        reasons.append(f"自动化测试未通过（退出码 {report.exit_code}）")
    if report.e2e_status == "Failed":
        reasons.append("端到端测试未通过")

    actual = summarize_cases(report.cases)
    if any(getattr(report.summary, k) != getattr(actual, k) for k in ("total", "passed", "failed", "skipped")):
        reasons.append("测试报告汇总与用例明细不一致")
    if actual.failed:
        reasons.append(f"自动化测试有 {actual.failed} 个用例失败或出错")
    if report.parse_mode == "raw_output" or not actual.total:
        reasons.append("缺少本轮可解析的结构化测试用例，请检查报告格式和路径")
    elif not actual.failed and not actual.passed:
        reasons.append("全部测试用例均被跳过，请至少执行并通过一个用例")
    return reasons


def check_accepted_report(
    git: GitManager, integration_dir: Path, run_slug: str, verified_commit_sha: str, run_id: str,
) -> tuple[bool, str]:
    """Recheck committed evidence before trusting a previously successful acceptance."""
    valid, detail = check_report_validity(git, integration_dir, run_slug, verified_commit_sha)
    if not valid:
        return False, detail
    path = f".agentforge/runs/{run_slug}/verify/test-report.yaml"
    try:
        raw = git._run_git(["cat-file", "blob", f"HEAD:{path}"], cwd=integration_dir).stdout
        report = TestReportArtifact.model_validate(yaml.safe_load(raw))
    except (GitError, OSError, ValueError, yaml.YAMLError):
        return False, "归档测试报告缺失或无法解析，请重新验收"
    if report.verified_commit_sha != verified_commit_sha or report.header.run_id != run_id:
        return False, "归档测试报告与本次运行或受验提交不匹配，请重新验收"
    if reasons := evidence_blockers(report):
        return False, "；".join([*reasons, "请重新验收"])
    return True, detail
