"""Stage 3 orchestrator: Quality Verification, Code Review, TestGen, AutoTests, Triage, Audit & AcceptanceReport."""

from __future__ import annotations

import yaml

from agentforge.adapters.base import AdapterCapabilityError, ExitReason, ReadOnlyCapabilityError
from agentforge.config.roles import RoleResolutionError
from agentforge.config.skills import SkillLoadError
from agentforge.contracts.base import ArtifactHeader, sha256_file
from agentforge.contracts.impl import TaskDAGArtifact
from agentforge.contracts.spec import SpecBundleArtifact
from agentforge.contracts.verify import (
    AcceptanceReportArtifact,
    ACVerdict,
    AuditDraft,
    FindingItem,
    FindingsArtifact,
    FindingsPayload,
    FixTrailEntry,
    ReReviewPayload,
    RootCause,
    TestReportArtifact,
    TestSummary,
    TriageResult,
    VerificationRulesArtifact,
)
from agentforge.kernel.gates import (
    MISSING_TEST_CMD_GUIDANCE,
    check_report_validity,
    enforce_evidence_sufficiency,
    run_diff_secret_scan,
    run_scope_guard,
    run_test_regression_guard,
    run_test_scope_guard,
)
from agentforge.kernel.store import new_id
from agentforge.prompts.stage3 import (
    build_audit_prompt,
    build_code_review_prompt,
    build_fix_finding_prompt,
    build_rereview_prompt,
    build_testgen_prompt,
    build_triage_prompt,
)
from agentforge.stages.context import (
    CrossStageRollbackSignal,
    StageContext,
    invoke_structured_with_self_heal,
)


def _load_spec_and_acs(ctx: StageContext) -> tuple[str, list[str], list[str], int | None, str]:
    """Return (ac_source, required_acs, optional_acs, spec_version, spec_summary)."""
    if ctx.run.entry_mode == "verify":
        parts = ["Independent branch verification (no SpecBundle)."]
        if ctx.requirement_text.strip():
            parts.append(f"Verification Context:\n{ctx.requirement_text.strip()[:4000]}")
        if ctx.reference_paths:
            parts.append(
                "Read-only repository snapshots:\n"
                + "\n".join(f"- {repo}: {path}" for repo, path in ctx.reference_paths.items())
            )
        if ctx.image_paths:
            parts.append(
                "Reference screenshots/images (inspect directly via Read tool or multimodal input):\n"
                + "\n".join(f"- {path}" for path in ctx.image_paths)
            )
        return "none", [], [], None, "\n\n".join(parts)

    bundle_path = ctx.artifacts.abs_path("spec", "spec-bundle.yaml")
    if not bundle_path.is_file():
        return "none", [], [], None, ""

    bundle = ctx.artifacts.read_yaml("spec", "spec-bundle.yaml", SpecBundleArtifact)
    parts = [f"Requirement: {bundle.requirement_summary}"]
    if bundle.source == "requirement":
        spec_path = ctx.artifacts.rel_path("spec", "prd.md")
        context_path = ctx.artifacts.rel_path("spec", "context.md")
        parts.append(f"Use the full approved specification at `{spec_path}` and its source excerpts and contracts at `{context_path}`.")
    if ctx.reference_paths:
        parts.append("Read-only repository snapshots:\n" + "\n".join(f"- {repo}: {path}" for repo, path in ctx.reference_paths.items()))
    if ctx.image_paths:
        parts.append(
            "Reference screenshots/images (inspect directly via Read tool or multimodal input):\n"
            + "\n".join(f"- {path}" for path in ctx.image_paths)
        )
    for fname in ("prd.md", "td.md", "manual-spec.md"):
        p = ctx.artifacts.abs_path("spec", fname)
        if p.is_file():
            parts.append(f"--- {fname} ---\n" + p.read_text(encoding="utf-8")[:5000])

    if bundle.ac_source == "tasks.yaml":
        tasks_path = ctx.artifacts.abs_path("impl", "tasks.yaml")
        if tasks_path.is_file():
            dag = ctx.artifacts.read_yaml("impl", "tasks.yaml", TaskDAGArtifact)
            req_acs = [ac.id for ac in dag.acceptance_criteria if ac.required]
            opt_acs = [ac.id for ac in dag.acceptance_criteria if not ac.required]
            parts.append("--- tasks.yaml ACs ---\n" + "\n".join(f"- {ac.id}: {ac.description}" for ac in dag.acceptance_criteria))
            return "tasks.yaml", req_acs, opt_acs, bundle.header.version, "\n\n".join(parts)

    return bundle.ac_source, bundle.required_acs, bundle.optional_acs, bundle.header.version, "\n\n".join(parts)


async def _freeze_rules(ctx: StageContext) -> tuple[VerificationRulesArtifact, str]:
    """FR-S3-01: Freeze verification-rules.yaml (NEVER part of report-archive whitelist!)."""
    ac_source, req_acs, opt_acs, spec_ver, spec_summary = _load_spec_and_acs(ctx)
    rules_path = ctx.artifacts.abs_path("verify", "verification-rules.yaml")
    step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S3-FreezeRules")
    if step and step.status == "COMPLETED" and rules_path.is_file():
        return ctx.artifacts.read_yaml("verify", "verification-rules.yaml", VerificationRulesArtifact), spec_summary

    submitted_sha = ctx.run.submitted_commit_sha or ctx.git.get_head_sha(ctx.integration_dir)
    if not ctx.run.submitted_commit_sha:
        ctx.run = ctx.store.update_run(ctx.run.run_id, submitted_commit_sha=submitted_sha)

    rules = VerificationRulesArtifact(
        header=ArtifactHeader(
            artifact_id=f"VER-RULES-C{ctx.run.current_cycle}",
            artifact_type="verification_rules",
            run_id=ctx.run.run_id,
            stage="stage3",
            version=ctx.run.current_cycle,
            status="frozen",
            producer="engine:kernel",
        ),
        entry_mode=ctx.run.entry_mode if ctx.run.entry_mode in ("lite", "manual", "verify", "requirement") else "requirement",  # type: ignore[arg-type]
        ac_source=ac_source,  # type: ignore[arg-type]
        base_commit_sha=ctx.run.base_commit_sha,
        submitted_commit_sha=submitted_sha,
        spec_version=spec_ver,
        test_cmd=ctx.config.project.test,
        e2e_cmd=ctx.config.project.e2e,
        required_acs=req_acs,
        optional_acs=opt_acs,
    )
    ctx.artifacts.write_yaml("verify", "verification-rules.yaml", rules)
    sha = ctx.git.commit_all(
        ctx.integration_dir,
        subject=f"docs(af): freeze Stage 3 verification rules (cycle {ctx.run.current_cycle})",
        trailers={
            "AgentForge-Run": ctx.run.run_id,
            "AgentForge-Cycle": str(ctx.run.current_cycle),
            "AgentForge-Commit-Kind": "rules-freeze",
            "AgentForge-Stage": "stage3",
            "AgentForge-Step": "S3-FreezeRules",
        },
        paths=[ctx.artifacts.rel_path("verify", "verification-rules.yaml")],
    )
    ctx.upsert_step("S3-FreezeRules", "stage3", status="COMPLETED", commit_sha=sha)
    return rules, spec_summary


def _blocking_open_findings(findings: list[FindingItem]) -> list[FindingItem]:
    return [
        f
        for f in findings
        if f.severity in ("Blocker", "Critical", "Major") and f.status in ("open", "fixed")
    ]


def _normalize_new_findings(findings: list[FindingItem]) -> list[FindingItem]:
    """Force newly reported review findings to start as open without model-supplied waivers."""
    return [
        f.model_copy(
            update={
                "status": "open",
                "waiver_reason": None,
                "fixed_in_commit": None,
                "verified_in_round": None,
            }
        )
        for f in findings
    ]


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


async def _run_rereview_step(
    ctx: StageContext,
    step_key: str,
    fix_sha: str,
    target_findings: list[FindingItem],
    findings_art: FindingsArtifact,
    round_num: int,
) -> tuple[bool, list[FindingItem]]:
    """Independent read-only S3-ReReview reviewing ONLY this round's fix diff."""
    fix_diff = ctx.git.unified_diff(f"{fix_sha}~1", fix_sha, ctx.integration_dir)
    f_yaml = yaml.safe_dump([f.model_dump(mode="json") for f in target_findings], sort_keys=False, allow_unicode=True)
    review_adapter, resolved_role = ctx.resolve_role("reviewer")
    rr_payload, _ = await invoke_structured_with_self_heal(
        ctx=ctx,
        role="reviewer",
        step_key=step_key,
        stage="stage3",
        objective="Re-review fix diff against targeted findings",
        assembled=build_rereview_prompt(f_yaml, fix_diff, role=resolved_role),
        payload_model=ReReviewPayload,
        session_id=None,
        trigger_reason="rereview",
        resolved_pair=(review_adapter, resolved_role),
    )
    closed_map = {item.finding_id: item.closed for item in rr_payload.results}
    all_closed = True
    for f in target_findings:
        if closed_map.get(f.id, False):
            f.status = "verified"
            f.verified_in_round = round_num
        else:
            f.status = "open"
            all_closed = False

    added_new: list[FindingItem] = []
    if rr_payload.new_findings:
        existing_ids = {x.id for x in findings_art.findings}
        for nf in _normalize_new_findings(rr_payload.new_findings):
            if nf.id not in existing_ids:
                findings_art.findings.append(nf)
                existing_ids.add(nf.id)
                added_new.append(nf)

    ctx.artifacts.write_yaml("verify", "findings.yaml", findings_art)
    ctx.artifacts.write_text("verify", "code-review-report.md", ctx.artifacts.render_code_review_md(findings_art))
    ctx.upsert_step(step_key, "stage3", status="COMPLETED", commit_sha=fix_sha)

    rereview_passed = all_closed and not _blocking_open_findings(added_new)
    return rereview_passed, added_new


async def _run_code_review_and_fix_loop(
    ctx: StageContext,
    rules: VerificationRulesArtifact,
    spec_summary: str,
    fix_trail: list[FixTrailEntry],
) -> FindingsArtifact:
    """FR-S3-02 & FR-S3-03: Independent Code Review + Finding triage/fix/re-review loop."""
    cr_step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S3-CR")
    findings_path = ctx.artifacts.abs_path("verify", "findings.yaml")

    if cr_step and cr_step.status == "COMPLETED" and findings_path.is_file():
        findings_art = ctx.artifacts.read_yaml("verify", "findings.yaml", FindingsArtifact)
    else:
        review_adapter, resolved_role = ctx.resolve_role("reviewer")
        diff_text = ctx.git.unified_diff(rules.base_commit_sha, "HEAD", ctx.integration_dir)
        payload, _ = await invoke_structured_with_self_heal(
            ctx=ctx,
            role="reviewer",
            step_key="S3-CR",
            stage="stage3",
            objective="Independent Code Review",
            assembled=build_code_review_prompt(diff_text, spec_summary, rules.entry_mode, role=resolved_role),
            payload_model=FindingsPayload,
            session_id=None,
            resolved_pair=(review_adapter, resolved_role),
        )
        findings_art = FindingsArtifact(
            header=ArtifactHeader(
                artifact_id=f"FND-REPORT-C{ctx.run.current_cycle}",
                artifact_type="findings",
                run_id=ctx.run.run_id,
                stage="stage3",
                version=ctx.run.current_cycle,
                status="draft",
                producer=f"agent:{review_adapter.cli_name}:S3-CR",
            ),
            summary=payload.summary,
            findings=_normalize_new_findings(payload.findings),
        )
        ctx.artifacts.write_yaml("verify", "findings.yaml", findings_art)
        ctx.artifacts.write_text("verify", "code-review-report.md", ctx.artifacts.render_code_review_md(findings_art))
        ctx.upsert_step("S3-CR", "stage3", status="COMPLETED")

    # Root-cause routing on blocking findings
    blocking = _blocking_open_findings(findings_art.findings)
    for f in blocking:
        if f.root_cause == RootCause.REQUIREMENT_AMBIGUITY:
            ctx.escalate(
                "S3-CR",
                "ESCALATED_OTHER",
                f"Code Review finding {f.id} flagged REQUIREMENT_AMBIGUITY: {f.title} - {f.description}",
            )
        if f.root_cause == RootCause.DESIGN_OR_PLAN_DEFECT and rules.entry_mode != "verify":
            if rules.entry_mode == "requirement":
                ctx.escalate("S3-CR", "ESCALATED_REQUIREMENT", f"Review finding {f.id} requires revising the approved requirement or plan: {f.title}")
            raise CrossStageRollbackSignal("stage2", f"CR finding {f.id} ({f.title}) has root cause DESIGN_OR_PLAN_DEFECT")

    if not blocking:
        return findings_art

    # In independent `verify` mode we still fix or report; run bounded CR fix + re-review loop
    max_rounds = ctx.config.guardrails.max_cr_fix_rounds
    for r in range(1, max_rounds + 1):
        ctx.check_cancel()
        blocking = _blocking_open_findings(findings_art.findings)
        if not blocking:
            break

        fix_sha = await _apply_fix_in_worktree(ctx, f"S3-Fix:r{r}", blocking, extra_context="")
        for f in blocking:
            f.status = "fixed"
            f.fixed_in_commit = fix_sha

        rereview_passed, _ = await _run_rereview_step(
            ctx=ctx,
            step_key=f"S3-ReReview:r{r}",
            fix_sha=fix_sha,
            target_findings=blocking,
            findings_art=findings_art,
            round_num=r,
        )

        fix_trail.append(
            FixTrailEntry(
                round=r,
                commit_sha=fix_sha,
                kind="fix-squash",
                finding_ids=[f.id for f in blocking],
                rereview_passed=rereview_passed,
            )
        )

        if not _blocking_open_findings(findings_art.findings):
            break

    return findings_art


async def _apply_fix_in_worktree(
    ctx: StageContext,
    step_key: str,
    findings: list[FindingItem],
    extra_context: str,
    trigger_reason: str = "cr_fix",
) -> str:
    try:
        adapter, resolved_role = ctx.resolve_role("fixer")
    except (RoleResolutionError, SkillLoadError, ValueError) as exc:
        ctx.escalate(step_key, "ESCALATED_OTHER", str(exc))
        raise  # unreachable
    from_sha = ctx.git.get_head_sha(ctx.integration_dir)
    safe_id = step_key.replace(":", "-")
    branch, wt_dir = ctx.git.create_task_worktree(
        ctx.run.run_slug,
        safe_id,
        from_sha=from_sha,
        bootstrap=ctx.config.project.worktree_bootstrap,
    )
    f_yaml = yaml.safe_dump([f.model_dump(mode="json") for f in findings], sort_keys=False, allow_unicode=True)
    delegation = ctx.build_write_delegation(
        resolved_role=resolved_role,
        step_key=step_key,
        objective="Fix blocking findings / production defects",
        assembled=build_fix_finding_prompt(f_yaml, extra_context=extra_context, role=resolved_role),
        workspace_path=wt_dir,
        workspace_commit_sha=from_sha,
        trigger_reason=trigger_reason,
    )
    try:
        res = await ctx.runner.invoke(adapter, delegation)
    except (ReadOnlyCapabilityError, AdapterCapabilityError) as exc:
        ctx.git.remove_worktree(wt_dir, branch=branch, symlinks=ctx.config.project.worktree_bootstrap.symlinks)
        ctx.escalate(step_key, "ESCALATED_OTHER", str(exc))
        raise  # unreachable
    if res.record.exit_reason != ExitReason.SUCCEEDED:
        ctx.git.remove_worktree(wt_dir, branch=branch, symlinks=ctx.config.project.worktree_bootstrap.symlinks)
        ctx.escalate(step_key, "ESCALATED_OTHER", f"{step_key} failed: {res.record.error_summary}")

    ctx.git.commit_all(wt_dir, subject=f"fix(af): {step_key}", allow_empty=True)
    changed = ctx.git.changed_files(from_sha, "HEAD", wt_dir)
    scope = run_scope_guard(changed, ctx.config.project.protected_paths, ctx.run.run_slug)
    if not scope.passed:
        ctx.git.remove_worktree(wt_dir, branch=branch, symlinks=ctx.config.project.worktree_bootstrap.symlinks)
        ctx.escalate(step_key, "ESCALATED_CHECK_FAILED", f"Fix Scope Guard failed: {'; '.join(scope.errors)}")

    merge_id = new_id("mrg")
    ctx.upsert_step(step_key, "stage3", status="MERGING", pending_merge_id=merge_id)
    sha = ctx.git.squash_merge_to_integration(
        integration_dir=ctx.integration_dir,
        task_branch=branch,
        subject=f"fix(af): apply {step_key}",
        trailers={
            "AgentForge-Run": ctx.run.run_id,
            "AgentForge-Cycle": str(ctx.run.current_cycle),
            "AgentForge-Merge-Id": merge_id,
            "AgentForge-Commit-Kind": "fix-squash",
            "AgentForge-Stage": "stage3",
            "AgentForge-Step": step_key,
            "AgentForge-Invocation": res.record.invocation_id,
            "AgentForge-Agent": adapter.cli_name,
        },
    )
    ctx.upsert_step(step_key, "stage3", status="COMPLETED", commit_sha=sha, pending_merge_id=None)
    ctx.git.remove_worktree(wt_dir, branch=branch, symlinks=ctx.config.project.worktree_bootstrap.symlinks)
    return sha


async def _run_testgen_step(
    ctx: StageContext,
    rules: VerificationRulesArtifact,
    spec_summary: str,
    round_num: int,
    failure_context: str = "",
) -> str | None:
    """FR-S3-04 & FR-S3-05: Generate tests in fresh worktree + TestScopeGuard + DiffSecretScan + TestRegressionGuard."""
    step_key = f"S3-TestGen:r{round_num}"
    existing = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, step_key)
    if existing and existing.status == "COMPLETED":
        return existing.commit_sha

    try:
        adapter, resolved_role = ctx.resolve_role("testgen")
    except (RoleResolutionError, SkillLoadError, ValueError) as exc:
        ctx.escalate(step_key, "ESCALATED_OTHER", str(exc))
        raise  # unreachable
    from_sha = ctx.git.get_head_sha(ctx.integration_dir)
    diff_text = ctx.git.unified_diff(rules.base_commit_sha, from_sha, ctx.integration_dir)
    branch, wt_dir = ctx.git.create_task_worktree(
        ctx.run.run_slug,
        f"testgen-r{round_num}",
        from_sha=from_sha,
        bootstrap=ctx.config.project.worktree_bootstrap,
    )
    delegation = ctx.build_write_delegation(
        resolved_role=resolved_role,
        step_key=step_key,
        objective="Generate/update automated tests covering acceptance criteria and changed behavior",
        assembled=build_testgen_prompt(
            diff_text=diff_text,
            spec_summary=spec_summary,
            test_patterns=ctx.config.project.test_file_patterns,
            failure_context=failure_context,
            role=resolved_role,
        ),
        workspace_path=wt_dir,
        workspace_commit_sha=from_sha,
        session_id_to_resume=None,
        attempt=round_num,
        trigger_reason="initial" if round_num == 1 else "triage_fix",
    )
    try:
        res = await ctx.runner.invoke(adapter, delegation)
    except (ReadOnlyCapabilityError, AdapterCapabilityError) as exc:
        ctx.git.remove_worktree(wt_dir, branch=branch, symlinks=ctx.config.project.worktree_bootstrap.symlinks)
        ctx.escalate(step_key, "ESCALATED_OTHER", str(exc))
        raise  # unreachable
    if res.record.exit_reason != ExitReason.SUCCEEDED:
        ctx.git.remove_worktree(wt_dir, branch=branch, symlinks=ctx.config.project.worktree_bootstrap.symlinks)
        ctx.escalate(step_key, "ESCALATED_OTHER", f"{step_key} failed: {res.record.error_summary}")

    ctx.git.commit_all(wt_dir, subject=f"test(af): {step_key}", allow_empty=True)
    changed = ctx.git.changed_files(from_sha, "HEAD", wt_dir)
    if not changed:
        ctx.git.remove_worktree(wt_dir, branch=branch, symlinks=ctx.config.project.worktree_bootstrap.symlinks)
        ctx.upsert_step(step_key, "stage3", status="COMPLETED")
        return None

    # FR-S3-05: TestScopeGuard + DiffSecretScanner + TestRegressionGuard
    test_scope = run_test_scope_guard(changed, ctx.config.project.test_file_patterns, ctx.run.run_slug)
    wt_diff = ctx.git.unified_diff(from_sha, "HEAD", wt_dir, context=0)
    sec = run_diff_secret_scan(wt_diff)
    reg = run_test_regression_guard(wt_diff, ctx.config.project.test_file_patterns)
    gate_errors = test_scope.errors + sec.errors + reg.errors
    if gate_errors:
        ctx.git.remove_worktree(wt_dir, branch=branch, symlinks=ctx.config.project.worktree_bootstrap.symlinks)
        ctx.escalate(
            "S3-TestScope",
            "ESCALATED_CHECK_FAILED",
            f"Test scope / security / regression check failed: {'; '.join(gate_errors)}",
        )

    merge_id = new_id("mrg")
    ctx.upsert_step(step_key, "stage3", status="MERGING", pending_merge_id=merge_id)
    sha = ctx.git.squash_merge_to_integration(
        integration_dir=ctx.integration_dir,
        task_branch=branch,
        subject=f"test(af): add automated tests ({step_key})",
        trailers={
            "AgentForge-Run": ctx.run.run_id,
            "AgentForge-Cycle": str(ctx.run.current_cycle),
            "AgentForge-Merge-Id": merge_id,
            "AgentForge-Commit-Kind": "testgen-squash",
            "AgentForge-Stage": "stage3",
            "AgentForge-Step": step_key,
            "AgentForge-Invocation": res.record.invocation_id,
            "AgentForge-Agent": adapter.cli_name,
        },
    )
    ctx.upsert_step(step_key, "stage3", status="COMPLETED", commit_sha=sha, pending_merge_id=None)
    ctx.git.remove_worktree(wt_dir, branch=branch, symlinks=ctx.config.project.worktree_bootstrap.symlinks)
    return sha


async def _run_tests_and_triage_loop(
    ctx: StageContext,
    rules: VerificationRulesArtifact,
    spec_summary: str,
    findings_art: FindingsArtifact,
    fix_trail: list[FixTrailEntry],
) -> TestReportArtifact:
    """FR-S3-06, FR-S3-07, FR-S3-08: Run automated tests (+ optional E2E) and triage failures up to cap."""
    max_triage = ctx.config.guardrails.max_triage_rounds
    raw_test_cmd = (rules.test_cmd or "").strip()

    # Ensure integration worktree has dependencies ready before running tests
    ctx.git.ensure_worktree_bootstrap(ctx.integration_dir, ctx.config.project.worktree_bootstrap)

    if not raw_test_cmd:
        verified_sha = ctx.git.get_head_sha(ctx.integration_dir)
        test_report = TestReportArtifact(
            header=ArtifactHeader(
                artifact_id="TEST-001",
                artifact_type="test_report",
                run_id=ctx.run.run_id,
                stage="stage3",
                status="frozen",
                producer="engine:kernel",
            ),
            verified_commit_sha=verified_sha,
            command="(未配置测试命令)",
            exit_code=-1,
            duration_ms=0,
            parse_mode="not_configured",
            summary=TestSummary(),
            cases=[],
            redacted_excerpt="未执行自动化测试：当前项目未配置也未探测到 project.test 测试命令。",
            e2e_status="NotApplicable",
            e2e_summary="",
        )
        ctx.artifacts.write_yaml("verify", "test-report.yaml", test_report)
        ctx.artifacts.write_text("verify", "test-report.md", ctx.artifacts.render_test_report_md(test_report))
        ctx.upsert_step("S3-AutoTests", "stage3", status="FAILED", commit_sha=verified_sha)
        return test_report

    for t_round in range(max_triage + 1):
        ctx.check_cancel()
        verified_sha = ctx.git.get_head_sha(ctx.integration_dir)
        test_report = await ctx.cmd_runner.run_tests_with_evidence(
            run_id=ctx.run.run_id,
            verified_commit_sha=verified_sha,
            test_cmd=raw_test_cmd,
            cwd=ctx.integration_dir,
            report_cfg=ctx.config.project.test_report,
            e2e_cmd=rules.e2e_cmd,
        )
        ctx.artifacts.write_yaml("verify", "test-report.yaml", test_report)
        ctx.artifacts.write_text("verify", "test-report.md", ctx.artifacts.render_test_report_md(test_report))

        tests_passed = test_report.exit_code == 0 and test_report.e2e_status != "Failed"
        if tests_passed:
            ctx.upsert_step("S3-AutoTests", "stage3", status="COMPLETED", commit_sha=verified_sha)
            return test_report

        ctx.upsert_step("S3-AutoTests", "stage3", status="FAILED")
        # If this run was resuming from a manual rescue commit (PENDING_REVERIFY) and test STILL fails -> report failure & block!
        if ctx.extra_state.pop("is_manual_reverify", False):
            ctx.escalate(
                "S3-AutoTests",
                "ESCALATED_CHECK_FAILED",
                f"Re-verification after manual commit failed tests (exit_code={test_report.exit_code}): {test_report.redacted_excerpt[:500]}",
            )

        if t_round >= max_triage:
            return test_report

        # Run independent read-only S3-Triage[t]
        review_adapter, resolved_role = ctx.resolve_role("reviewer")
        diff_text = ctx.git.unified_diff(rules.base_commit_sha, verified_sha, ctx.integration_dir)
        excerpt = test_report.redacted_excerpt + ("\nE2E:\n" + test_report.e2e_summary if test_report.e2e_status == "Failed" else "")
        triage, _ = await invoke_structured_with_self_heal(
            ctx=ctx,
            role="reviewer",
            step_key=f"S3-Triage:{t_round + 1}",
            stage="stage3",
            objective="Triage test failure root cause",
            assembled=build_triage_prompt(excerpt, diff_text, role=resolved_role),
            payload_model=TriageResult,
            session_id=None,
            trigger_reason="triage",
            resolved_pair=(review_adapter, resolved_role),
        )
        ctx.upsert_step(f"S3-Triage:{t_round + 1}", "stage3", status="COMPLETED")

        if triage.root_cause == RootCause.TEST_DEFECT:
            tg_sha = await _run_testgen_step(ctx, rules, spec_summary, round_num=t_round + 2, failure_context=f"{triage.summary}\n{excerpt}")
            if tg_sha:
                fix_trail.append(FixTrailEntry(round=t_round + 1, commit_sha=tg_sha, kind="testgen-squash"))
        elif triage.root_cause == RootCause.IMPLEMENTATION_DEFECT:
            synth = FindingItem(
                id=f"FND-TRIAGE-{t_round + 1}",
                severity="Critical",
                file=triage.affected_files[0] if triage.affected_files else ".",
                title="Test failure root cause: IMPLEMENTATION_DEFECT",
                description=triage.summary,
                suggestion=triage.recommended_action,
                root_cause=RootCause.IMPLEMENTATION_DEFECT,
            )
            existing_ids = {f.id for f in findings_art.findings}
            if synth.id not in existing_ids:
                findings_art.findings.append(synth)
            else:
                synth = next(f for f in findings_art.findings if f.id == synth.id)
                synth.status = "open"

            # Apply production code fix AND run independent diff-only S3-ReReview before re-running tests (FR-S3-08)
            max_rr_rounds = max(1, ctx.config.guardrails.max_cr_fix_rounds)
            triage_targets: list[FindingItem] = [synth]
            rereview_ok = False
            for rr in range(1, max_rr_rounds + 1):
                ctx.check_cancel()
                fix_step = f"S3-Fix:triage{t_round + 1}" if rr == 1 else f"S3-Fix:triage{t_round + 1}-r{rr}"
                rr_step = f"S3-ReReview:triage{t_round + 1}" if rr == 1 else f"S3-ReReview:triage{t_round + 1}-r{rr}"
                fix_sha = await _apply_fix_in_worktree(
                    ctx, fix_step, triage_targets, extra_context=excerpt, trigger_reason="triage_fix"
                )
                for tf in triage_targets:
                    tf.status = "fixed"
                    tf.fixed_in_commit = fix_sha

                rereview_passed, new_findings = await _run_rereview_step(
                    ctx=ctx,
                    step_key=rr_step,
                    fix_sha=fix_sha,
                    target_findings=triage_targets,
                    findings_art=findings_art,
                    round_num=t_round + 1,
                )
                fix_trail.append(
                    FixTrailEntry(
                        round=t_round + 1,
                        commit_sha=fix_sha,
                        kind="fix-squash",
                        finding_ids=[tf.id for tf in triage_targets],
                        rereview_passed=rereview_passed,
                    )
                )
                remaining = _blocking_open_findings(triage_targets + new_findings)
                if rereview_passed and not remaining:
                    rereview_ok = True
                    break
                triage_targets = remaining

            if not rereview_ok:
                # Re-review still blocked after retry cap; stop re-running tests so acceptance gate blocks cleanly
                return test_report
        elif triage.root_cause == RootCause.DESIGN_OR_PLAN_DEFECT and rules.entry_mode != "verify":
            if rules.entry_mode == "requirement":
                ctx.escalate(f"S3-Triage:{t_round + 1}", "ESCALATED_REQUIREMENT", f"Test triage requires revising the approved requirement or plan: {triage.summary}")
            raise CrossStageRollbackSignal("stage2", f"Test triage identified DESIGN_OR_PLAN_DEFECT: {triage.summary}")
        else:
            ctx.escalate(
                "S3-AutoTests",
                "ESCALATED_CHECK_FAILED",
                f"Test failure triage ({triage.root_cause.value}): {triage.summary}",
            )

    return test_report


def _try_complete_final_approval(ctx: StageContext) -> tuple[AcceptanceReportArtifact | None, str | None]:
    """Verify whether the previously approved acceptance report and commit are still valid.

    Returns:
      - (acceptance, None) when final_approved is present AND the approved report/commit are unchanged & valid.
      - (None, reason) when final_approved was present but the report or commit changed and needs re-verification.
      - (None, None) when this invocation is not resuming from S3-FinalApproval.
    """
    if not ctx.extra_state.pop("final_approved", False):
        return None, None

    expected_report_sha = ctx.extra_state.pop("expected_report_sha", None)
    expected_verified_sha = ctx.extra_state.pop("expected_verified_sha", None)
    expected_acceptance_sha256 = ctx.extra_state.pop("expected_acceptance_sha256", None)

    audit_step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S3-Audit")
    if not audit_step or audit_step.status != "COMPLETED":
        return None, "S3-Audit 尚未完成"

    acc_path = ctx.artifacts.abs_path("verify", "acceptance-report.yaml")
    if not acc_path.is_file():
        return None, "acceptance-report.yaml 缺失"

    if expected_acceptance_sha256 and sha256_file(acc_path) != expected_acceptance_sha256:
        return None, "acceptance-report.yaml 内容已发生变化"

    try:
        acceptance = ctx.artifacts.read_yaml("verify", "acceptance-report.yaml", AcceptanceReportArtifact)
    except Exception as exc:
        return None, f"acceptance-report.yaml 无法解析: {exc}"

    if not acceptance.passed:
        return None, "已归档准出报告未通过"

    mismatched_digests = ctx.artifacts.verify_digests(acceptance.files)
    if mismatched_digests:
        return None, f"报告关联证据文件已变化: {', '.join(mismatched_digests)}"

    verified_sha = expected_verified_sha or ctx.run.verified_commit_sha
    if not verified_sha or acceptance.verified_commit_sha != verified_sha:
        return None, "受验提交 verified_commit_sha 已变化"

    if not ctx.git.is_clean(ctx.integration_dir):
        if not ctx.git.is_clean_for_merge(ctx.integration_dir):
            ctx.escalate(
                "S3-FinalApproval",
                "ESCALATED_OTHER",
                "集成工作目录存在未提交的本地修改，无法完成最终批准；请先提交或清理修改后重新验证。",
            )
        return None, "验证报告目录存在未提交修改"

    head_sha = ctx.git.get_head_sha(ctx.integration_dir)
    target_report_sha = expected_report_sha or audit_step.commit_sha
    if target_report_sha and head_sha != target_report_sha:
        return None, f"集成分支 HEAD 已从 {target_report_sha[:8]} 变更为 {head_sha[:8]}"

    valid, detail = check_report_validity(ctx.git, ctx.integration_dir, ctx.run.run_slug, verified_sha)
    if not valid:
        return None, f"报告有效性复核未通过: {detail}"

    ctx.upsert_step("S3-FinalApproval", "stage3", status="COMPLETED", commit_sha=head_sha)
    ctx.event_log.append(
        "stage.completed",
        payload={
            "stage": "stage3",
            "verified_commit_sha": verified_sha,
            "passed": True,
            "reused_approved_report": True,
        },
    )
    return acceptance, None


async def run_stage3(ctx: StageContext) -> AcceptanceReportArtifact:
    """Execute Stage 3: FreezeRules -> CodeReview -> Fix/ReReview -> TestGen -> AutoTests/E2E -> Triage -> Audit -> ReportArchive."""
    ctx.run = ctx.store.update_run(ctx.run.run_id, current_stage="stage3")
    ctx.event_log.append("stage.started", payload={"stage": "stage3", "cycle": ctx.run.current_cycle})

    final_reject_feedback = ctx.extra_state.pop("final_reject_feedback", "")
    if final_reject_feedback:
        raise CrossStageRollbackSignal("stage2", final_reject_feedback)

    # If resuming from S3-FinalApproval, validate the already-approved report instead of re-running tests & audit
    approved_report, stale_reason = _try_complete_final_approval(ctx)
    if approved_report is not None:
        return approved_report
    if stale_reason is not None:
        ctx.event_log.append(
            "stage3.final_approval_stale",
            payload={"reason": stale_reason, "cycle": ctx.run.current_cycle},
        )
        # Invalidate prior Stage 3 verification steps so the updated code/report is fully re-verified
        # and paused again at S3-FinalApproval for human confirmation of the NEW report.
        for reset_step in ("S3-CR", "S3-TestGen:r1", "S3-AutoTests", "S3-Audit"):
            if ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, reset_step):
                ctx.upsert_step(reset_step, "stage3", status="PENDING", commit_sha=None)

    rules, spec_summary = await _freeze_rules(ctx)
    fix_trail: list[FixTrailEntry] = []

    # FR-S3-02 & FR-S3-03: Code Review & Fix/ReReview loop
    findings_art = await _run_code_review_and_fix_loop(ctx, rules, spec_summary, fix_trail)

    # FR-S3-04 & FR-S3-05: Generate Tests + TestScopeGuard (skip if already generated in this cycle)
    tg_sha = await _run_testgen_step(ctx, rules, spec_summary, round_num=1)
    if tg_sha:
        fix_trail.append(FixTrailEntry(round=1, commit_sha=tg_sha, kind="testgen-squash"))

    # FR-S3-06, FR-S3-07, FR-S3-08: Automated Tests + E2E + Triage loop
    test_report = await _run_tests_and_triage_loop(ctx, rules, spec_summary, findings_art, fix_trail)
    verified_sha = test_report.verified_commit_sha

    # FR-S3-09: Audit & Deterministic Acceptance Gate
    blocking_reasons: list[str] = []
    open_blocking = _blocking_open_findings(findings_art.findings)
    if open_blocking:
        blocking_reasons.append(
            f"存在未解决的阻断审查问题：{', '.join(f'{f.id}({f.severity})' for f in open_blocking)}"
        )

    verdicts: list[ACVerdict] = []
    config_guidance: str | None = None
    unverifiable_req_acs: list[str] = []

    if test_report.parse_mode == "not_configured":
        blocking_reasons.append("未执行自动化测试（未配置 project.test 测试命令）")
        config_guidance = MISSING_TEST_CMD_GUIDANCE
        if rules.entry_mode != "verify":
            all_acs = [(ac, True) for ac in rules.required_acs] + [(ac, False) for ac in rules.optional_acs]
            for ac_id, is_req in all_acs:
                verdicts.append(
                    ACVerdict(
                        ac_id=ac_id,
                        required=is_req,
                        status="Unverifiable",
                        evidence_case_ids=[],
                        rationale="未配置自动化测试命令，未执行自动化测试，无法核验该验收标准。",
                        config_guidance=MISSING_TEST_CMD_GUIDANCE,
                    )
                )
                if is_req:
                    unverifiable_req_acs.append(ac_id)
    else:
        if test_report.exit_code != 0:
            blocking_reasons.append(f"自动化测试未通过（退出码 {test_report.exit_code}）")
        if test_report.e2e_status == "Failed":
            blocking_reasons.append("端到端测试未通过")

        if rules.entry_mode != "verify":
            audit_adapter, resolved_role = ctx.resolve_role("auditor")
            findings_summary = _format_compact_findings_for_audit(findings_art)
            test_evidence = _format_compact_test_evidence_for_audit(test_report)
            audit_draft, _ = await invoke_structured_with_self_heal(
                ctx=ctx,
                role="auditor",
                step_key="S3-Audit",
                stage="stage3",
                objective="Audit AC satisfaction against real test evidence",
                assembled=build_audit_prompt(
                    required_acs=rules.required_acs,
                    optional_acs=rules.optional_acs,
                    spec_summary=spec_summary,
                    findings_yaml=findings_summary,
                    test_report_yaml=test_evidence,
                    role=resolved_role,
                ),
                payload_model=AuditDraft,
                session_id=None,
                resolved_pair=(audit_adapter, resolved_role),
            )
            verdicts, ac_blocking, config_guidance = enforce_evidence_sufficiency(
                audit_draft=audit_draft,
                test_report=test_report,
                required_acs=rules.required_acs,
                optional_acs=rules.optional_acs,
            )
            blocking_reasons.extend(ac_blocking)
            unverifiable_req_acs = [v.ac_id for v in verdicts if v.required and v.status == "Unverifiable"]

    passed = len(blocking_reasons) == 0
    check_line, result_line = ctx.artifacts.build_homepage_lines(
        entry_mode=rules.entry_mode,
        passed=passed,
        test_report=test_report,
        blocking_reasons=blocking_reasons,
        unverifiable_required_acs=unverifiable_req_acs,
    )

    # Compute digests for report artifacts
    report_files = [
        ctx.artifacts.rel_path("verify", fname)
        for fname in ("findings.yaml", "code-review-report.md", "test-report.yaml", "test-report.md")
        if ctx.artifacts.abs_path("verify", fname).is_file()
    ]
    acceptance = AcceptanceReportArtifact(
        header=ArtifactHeader(
            artifact_id=f"VER-ACCEPT-C{ctx.run.current_cycle}",
            artifact_type="acceptance_report",
            run_id=ctx.run.run_id,
            stage="stage3",
            version=ctx.run.current_cycle,
            status="frozen",
            producer="engine:kernel",
            derived_from=report_files,
        ),
        entry_mode=rules.entry_mode,
        submitted_commit_sha=rules.submitted_commit_sha,
        verified_commit_sha=verified_sha,
        fix_trail=fix_trail,
        verdicts=verdicts,
        check_scope_line=check_line,
        result_line=result_line,
        passed=passed,
        blocking_reasons=blocking_reasons,
        config_guidance=config_guidance,
        files=ctx.artifacts.compute_digests(report_files),
    )

    ctx.artifacts.write_yaml("verify", "acceptance-report.yaml", acceptance)
    ctx.artifacts.write_text("verify", "acceptance-report.md", ctx.artifacts.render_acceptance_md(acceptance))
    ctx.artifacts.write_text(
        "verify",
        "delivery-summary.md",
        ctx.artifacts.render_delivery_summary_md(acceptance, ctx.run.integration_branch),
    )

    # Archive ONLY report whitelist files with AgentForge-Commit-Kind: report-archive (TD §7.3)!
    archive_paths = [
        ctx.artifacts.rel_path("verify", fname)
        for fname in (
            "findings.yaml",
            "test-report.yaml",
            "acceptance-report.yaml",
            "code-review-report.md",
            "test-report.md",
            "acceptance-report.md",
            "delivery-summary.md",
        )
        if ctx.artifacts.abs_path("verify", fname).is_file()
    ]
    archive_sha = ctx.git.commit_all(
        ctx.integration_dir,
        subject=f"docs(af): archive Stage 3 verification reports (cycle {ctx.run.current_cycle})",
        trailers={
            "AgentForge-Run": ctx.run.run_id,
            "AgentForge-Cycle": str(ctx.run.current_cycle),
            "AgentForge-Commit-Kind": "report-archive",
            "AgentForge-Stage": "stage3",
            "AgentForge-Step": "S3-Audit",
        },
        paths=archive_paths,
    )

    ctx.run = ctx.store.update_run(ctx.run.run_id, verified_commit_sha=verified_sha)
    ctx.upsert_step("S3-Audit", "stage3", status="COMPLETED" if passed else "FAILED", commit_sha=archive_sha)

    if not passed:
        ctx.escalate(
            "S3-Audit",
            "ESCALATED_CHECK_FAILED",
            f"{result_line}" + (f"\n{config_guidance}" if config_guidance else ""),
            extra={"blocking_reasons": blocking_reasons, "config_guidance": config_guidance},
        )

    if ctx.run.hitl_mode == "standard":
        acc_digest = sha256_file(ctx.artifacts.abs_path("verify", "acceptance-report.yaml"))
        ctx.pause_hitl(
            "S3-FinalApproval",
            [
                ctx.artifacts.rel_path("verify", "delivery-summary.md"),
                ctx.artifacts.rel_path("verify", "acceptance-report.md"),
            ],
            f"Verification passed ({result_line}); awaiting final human sign-off.",
            extra={
                "kind": "approve_final",
                "approved_report_sha": archive_sha,
                "verified_commit_sha": verified_sha,
                "acceptance_report_sha256": acc_digest,
            },
        )

    ctx.event_log.append(
        "stage.completed",
        payload={"stage": "stage3", "verified_commit_sha": verified_sha, "passed": passed},
    )
    return acceptance
