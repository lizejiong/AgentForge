"""Artifact persistence, SHA-256 manifest freezing/verification, and engine Markdown rendering (two-line homepage)."""

from __future__ import annotations

from pathlib import Path
from typing import TypeVar

import yaml
from pydantic import BaseModel

from agentforge.contracts.base import FileDigest, sha256_file
from agentforge.contracts.impl import ChangeBundleArtifact, TaskDAGArtifact
from agentforge.contracts.verify import (
    AcceptanceReportArtifact,
    FindingsArtifact,
    TestReportArtifact,
)

T = TypeVar("T", bound=BaseModel)


class ArtifactManager:
    """Manages structured YAML artifacts, SHA-256 manifests, and engine-rendered Markdown views."""

    def __init__(self, integration_dir: Path, run_slug: str) -> None:
        self.integration_dir = integration_dir.resolve()
        self.run_slug = run_slug
        self.run_dir = self.integration_dir / ".agentforge" / "runs" / run_slug

    def rel_path(self, subdir: str, filename: str) -> str:
        return f".agentforge/runs/{self.run_slug}/{subdir}/{filename}"

    def abs_path(self, subdir: str, filename: str) -> Path:
        return self.run_dir / subdir / filename

    def write_yaml(self, subdir: str, filename: str, model: BaseModel) -> Path:
        target = self.abs_path(subdir, filename)
        target.parent.mkdir(parents=True, exist_ok=True)
        content = yaml.safe_dump(
            model.model_dump(mode="json", exclude_none=False),
            sort_keys=False,
            allow_unicode=True,
        )
        target.write_text(content, encoding="utf-8")
        return target

    def read_yaml(self, subdir: str, filename: str, model_cls: type[T]) -> T:
        target = self.abs_path(subdir, filename)
        raw = yaml.safe_load(target.read_text(encoding="utf-8"))
        return model_cls.model_validate(raw)

    def write_text(self, subdir: str, filename: str, content: str) -> Path:
        target = self.abs_path(subdir, filename)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def read_text(self, subdir: str, filename: str) -> str:
        return self.abs_path(subdir, filename).read_text(encoding="utf-8")

    def compute_digests(self, rel_paths: list[str]) -> list[FileDigest]:
        digests: list[FileDigest] = []
        for rel in rel_paths:
            fp = self.integration_dir / rel
            if fp.is_file():
                digests.append(FileDigest(path=rel, sha256=sha256_file(fp)))
        return digests

    def verify_digests(self, digests: list[FileDigest]) -> list[str]:
        mismatched: list[str] = []
        for d in digests:
            fp = self.integration_dir / d.path
            if not fp.is_file() or sha256_file(fp) != d.sha256:
                mismatched.append(d.path)
        return mismatched

    # -- Engine-Rendered Markdown Views (Single Source of Truth) --
    def render_tasks_md(self, dag: TaskDAGArtifact) -> str:
        lines = ["# 实施任务计划（Task DAG）", ""]
        if dag.summary:
            lines.extend([dag.summary, ""])
        if dag.acceptance_criteria:
            lines.extend(["## 验收标准（AC）", ""])
            for ac in dag.acceptance_criteria:
                tag = "必选" if ac.required else "可选"
                lines.append(f"- **{ac.id}** ({tag}): {ac.description}")
            lines.append("")

        lines.extend(["## 任务列表", ""])
        lines.append("| Wave | Task ID | 标题 | 依赖 | 关联 AC | 预计修改文件 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for t in sorted(dag.tasks, key=lambda x: (x.wave or 0, x.id)):
            deps = ", ".join(t.depends_on) or "-"
            acs = ", ".join(t.ac_refs) or "-"
            files = ", ".join(f"`{f}`" for f in t.expected_files) or "-"
            lines.append(f"| {t.wave or '-'} | `{t.id}` | {t.title} | {deps} | {acs} | {files} |")
        lines.append("")
        return "\n".join(lines)

    def render_diff_summary_md(self, bundle: ChangeBundleArtifact) -> str:
        lines = [
            "# 变更包摘要（ChangeBundle）",
            "",
            f"- **基线提交（`base_commit_sha`）**: `{bundle.base_commit_sha}`",
            f"- **送验提交（`submitted_commit_sha`）**: `{bundle.submitted_commit_sha}`",
            f"- **集成分支**: `{bundle.integration_branch}`",
            "",
            "## 任务执行汇总",
            "",
            "| Wave | Task ID | Agent | 状态 | Commit | 自检 | 耗时(ms) |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for t in bundle.tasks:
            sha = f"`{t.commit_sha[:8]}`" if t.commit_sha else "-"
            lines.append(
                f"| {t.wave} | `{t.task_id}` | `{t.agent}` | {t.status} | {sha} | {'通过' if t.self_check_passed else '未通过'} | {t.duration_ms} |"
            )
        lines.extend(["", "## 变更文件清单", ""])
        for f in bundle.changed_files:
            lines.append(f"- `{f}`")
        lines.append("")
        return "\n".join(lines)

    def render_code_review_md(self, findings: FindingsArtifact) -> str:
        lines = ["# Code Review 报告", ""]
        if findings.summary:
            lines.extend([findings.summary, ""])
        if not findings.findings:
            lines.extend(["未发现需要处理的问题。", ""])
            return "\n".join(lines)

        lines.extend(
            [
                "| ID | 严重度 | 状态 | 位置 | 标题 | 根因 |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for f in findings.findings:
            loc = f"`{f.file}:{f.line}`" if f.line else f"`{f.file}`"
            lines.append(f"| `{f.id}` | {f.severity} | {f.status} | {loc} | {f.title} | `{f.root_cause.value}` |")
        lines.append("")
        return "\n".join(lines)

    def render_test_report_md(self, report: TestReportArtifact) -> str:
        lines = [
            "# 自动化测试报告",
            "",
            f"- **最终受验提交（`verified_commit_sha`）**: `{report.verified_commit_sha}`",
        ]
        if report.parse_mode == "not_configured":
            lines.extend(
                [
                    "- **执行状态**: 未执行自动化测试（未配置 `project.test` 测试命令）",
                    f"- **解析模式**: `{report.parse_mode}`",
                    f"- **E2E 状态**: `{report.e2e_status}`",
                    "",
                ]
            )
        else:
            lines.extend(
                [
                    f"- **执行命令**: `{report.command}`",
                    f"- **退出码**: `{report.exit_code}`",
                    f"- **解析模式**: `{report.parse_mode}`",
                    f"- **耗时**: `{report.duration_ms} ms`",
                    f"- **用例汇总**: 总计 {report.summary.total} / 通过 {report.summary.passed} / 失败 {report.summary.failed} / 跳过 {report.summary.skipped}（通过率 {report.summary.pass_rate}%）",
                    f"- **E2E 状态**: `{report.e2e_status}`",
                    "",
                ]
            )
        if report.cases:
            lines.extend(
                [
                    "## 测试用例证据",
                    "",
                    "| 用例标识 | 状态 | 耗时(ms) | 摘要 |",
                    "| --- | --- | --- | --- |",
                ]
            )
            for c in report.cases[:200]:
                lines.append(f"| `{c.id}` | {c.status} | {c.duration_ms} | {c.assertion_summary.replace('|', '/')} |")
            lines.append("")
        if report.redacted_excerpt:
            lines.extend(["## 脱敏执行摘要", "", "```text", report.redacted_excerpt, "```", ""])
        return "\n".join(lines)

    @staticmethod
    def build_homepage_lines(
        entry_mode: str,
        passed: bool,
        test_report: TestReportArtifact,
        blocking_reasons: list[str],
        unverifiable_required_acs: list[str],
    ) -> tuple[str, str]:
        """Build the exact two-line homepage required by PRD §4.3 & TD §7.3:
        (`本次检查`, `本次结果`) accurately reflecting entry_mode, pass/fail, and Unverifiable coexistence.
        """
        not_configured = test_report.parse_mode == "not_configured"
        if entry_mode in ("standard", "requirement"):
            check_line = (
                "代码审查、自动化测试与本仓验收（基于冻结需求规格）"
                if entry_mode == "requirement"
                else "代码审查、自动化测试与需求验收（基于 PRD / TD）"
            )
            if passed:
                result_line = "通过：本仓已验收" if entry_mode == "requirement" else "通过：需求已验收"
            else:
                parts: list[str] = []
                if not_configured:
                    parts.append("未执行自动化测试（请先在 `.agentforge/config.yaml` 配置 `project.test` 测试命令）")
                elif test_report.exit_code == 0 and unverifiable_required_acs:
                    parts.append(
                        f"测试命令通过；但必选 AC（{', '.join(unverifiable_required_acs)}）缺少可核验证据被判为 Unverifiable，请配置结构化测试报告后重验"
                    )
                elif test_report.exit_code != 0:
                    failed_cnt = test_report.summary.failed
                    suffix = f"（{failed_cnt} 个用例失败）" if failed_cnt > 0 else f"（退出码 {test_report.exit_code}）"
                    parts.append(f"测试失败{suffix}")
                for r in blocking_reasons:
                    if not_configured and "未执行自动化测试" in r:
                        continue
                    if r not in parts:
                        parts.append(r)
                result_line = "未通过：" + "；".join(parts[:5]) if parts else "未通过：准出门禁未满足"
        elif entry_mode in ("lite", "manual"):
            check_line = "代码审查、自动化测试与任务清单验收（无 PRD / TD，AC 冻结自 `tasks.yaml`）"
            if passed:
                result_line = "通过：按任务清单验收"
            else:
                parts = []
                if not_configured:
                    parts.append("未执行自动化测试（请先在 `.agentforge/config.yaml` 配置 `project.test` 测试命令）")
                elif test_report.exit_code == 0 and unverifiable_required_acs:
                    parts.append(
                        f"测试命令通过；但必选 AC（{', '.join(unverifiable_required_acs)}）缺少可核验证据被判为 Unverifiable，请配置结构化测试报告后重验"
                    )
                elif test_report.exit_code != 0:
                    failed_cnt = test_report.summary.failed
                    suffix = f"（{failed_cnt} 个用例失败）" if failed_cnt > 0 else f"（退出码 {test_report.exit_code}）"
                    parts.append(f"测试失败{suffix}")
                for r in blocking_reasons:
                    if not_configured and "未执行自动化测试" in r:
                        continue
                    if r not in parts:
                        parts.append(r)
                result_line = "未通过：" + "；".join(parts[:5]) if parts else "未通过：任务清单准出门禁未满足"
        else:
            # Independent verify mode (no SpecBundle)
            check_line = "代码审查与自动化测试，**未检查需求覆盖**"
            if passed:
                result_line = "代码已审查，测试已通过。是否满足需求，本次未检查。"
            else:
                if not_configured:
                    parts = ["未执行自动化测试（请先在 `.agentforge/config.yaml` 配置 `project.test` 测试命令）"]
                    for r in blocking_reasons:
                        if "未执行自动化测试" not in r and r not in parts:
                            parts.append(r)
                    result_line = "未通过：" + "；".join(parts[:5])
                elif test_report.exit_code != 0:
                    failed_cnt = test_report.summary.failed
                    suffix = f"（{failed_cnt} 个用例失败）" if failed_cnt > 0 else f"（退出码 {test_report.exit_code}）"
                    result_line = f"未通过：测试失败{suffix}"
                elif blocking_reasons:
                    result_line = "未通过：" + "；".join(blocking_reasons[:5])
                else:
                    result_line = "未通过：代码审查或测试门禁未通过"

        return check_line, result_line

    def render_acceptance_md(self, report: AcceptanceReportArtifact) -> str:
        lines = [
            "# 准出报告（Acceptance Report）",
            "",
            f"- **本次检查**：{report.check_scope_line}",
            f"- **本次结果**：{report.result_line}",
            f"- **送验提交（`submitted_commit_sha`）**：`{report.submitted_commit_sha}`",
            f"- **最终受验提交（`verified_commit_sha`）**：`{report.verified_commit_sha}`",
            "",
        ]
        if report.config_guidance:
            lines.extend(["> **证据补配提示**：" + report.config_guidance, ""])

        if report.verdicts:
            lines.extend(
                [
                    "## 验收标准核验明细",
                    "",
                    "| AC ID | 必选 | 状态 | 证据用例 | 说明 |",
                    "| --- | --- | --- | --- | --- |",
                ]
            )
            for v in report.verdicts:
                ev = ", ".join(f"`{c}`" for c in v.evidence_case_ids) or "-"
                lines.append(
                    f"| `{v.ac_id}` | {'是' if v.required else '否'} | **{v.status}** | {ev} | {v.rationale.replace('|', '/')} |"
                )
            lines.append("")

        if report.fix_trail:
            lines.extend(
                [
                    "## 送验至最终受验修复轨迹",
                    "",
                    "| 轮次 | 类型 | Commit | 关联 Finding | 复审结果 |",
                    "| --- | --- | --- | --- | --- |",
                ]
            )
            for fx in report.fix_trail:
                fnds = ", ".join(fx.finding_ids) or "-"
                rr = "通过" if fx.rereview_passed is True else ("未通过" if fx.rereview_passed is False else "-")
                lines.append(f"| {fx.round} | `{fx.kind}` | `{fx.commit_sha[:8]}` | {fnds} | {rr} |")
            lines.append("")

        if report.blocking_reasons:
            lines.extend(["## 阻断原因", ""])
            for r in report.blocking_reasons:
                lines.append(f"- {r}")
            lines.append("")

        return "\n".join(lines)

    def render_delivery_summary_md(self, report: AcceptanceReportArtifact, integration_branch: str) -> str:
        lines = [
            "# 交付摘要（Delivery Summary）",
            "",
            f"- **本次检查**：{report.check_scope_line}",
            f"- **本次结果**：{report.result_line}",
            f"- **集成分支**：`{integration_branch}`",
            f"- **送验提交**：`{report.submitted_commit_sha}`",
            f"- **最终受验提交**：`{report.verified_commit_sha}`",
            "",
        ]
        if report.config_guidance:
            lines.extend(["> **补配提示**：" + report.config_guidance, ""])
        if report.passed:
            lines.extend(
                [
                    "## 下一步建议",
                    "",
                    f"可在审查无误后将 `{integration_branch}` 合入目标分支或推送发起 PR。",
                    "",
                ]
            )
        elif report.blocking_reasons:
            lines.extend(["## 待解决阻断项", ""])
            for r in report.blocking_reasons:
                lines.append(f"- {r}")
            lines.append("")
        return "\n".join(lines)
