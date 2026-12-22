"""Stage 2 offline, diff and external environment checks, with bounded rework."""

from __future__ import annotations

from agentforge.adapters.base import AdapterCapabilityError, ExitReason, ReadOnlyCapabilityError
from agentforge.config.roles import RoleResolutionError
from agentforge.config.skills import SkillLoadError
from agentforge.contracts.impl import TaskDAGArtifact
from agentforge.contracts.spec import SpecBundleArtifact
from agentforge.external_gate.manifest import ManifestError, MergedManifest
from agentforge.kernel.gates import (
    run_diff_secret_scan,
    run_placeholder_check,
    run_scope_guard,
    run_test_regression_guard,
)
from agentforge.kernel.store import new_id
from agentforge.prompts.stage2 import build_rework_prompt
from agentforge.stages._external import (
    candidate_manifest,
    check_external_evidence,
    ensure_test_changes,
)
from agentforge.stages.context import StageContext


async def _run_basic_and_diff_gates(ctx: StageContext, dag: TaskDAGArtifact, spec_summary: str) -> MergedManifest:
    """FR-S2-06 (BASIC check + Rework) and FR-S2-07 (Diff Gate)."""
    max_rework = ctx.config.guardrails.max_task_self_heal

    for round_idx in range(max_rework + 1):
        ctx.check_cancel()
        failures: list[str] = []

        # 1. Verify all tasks COMPLETED
        for t in dag.tasks:
            st = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, f"S2-Task:{t.id}")
            if not st or st.status != "COMPLETED":
                failures.append(f"Task {t.id} is not COMPLETED (status={st.status if st else 'missing'})")

        try:
            manifest = candidate_manifest(ctx, dag)
        except ManifestError as exc:
            failures.append(str(exc))
            manifest = MergedManifest()

        # 2. Placeholder check on added lines
        diff_u0 = ctx.git.unified_diff(ctx.run.base_commit_sha, "HEAD", ctx.integration_dir, context=0)
        ph = run_placeholder_check(diff_u0, ctx.run.run_slug)
        if not ph.passed:
            failures.extend(ph.errors)

        # 3. Full build / lint / test on integration
        ctx.git.ensure_worktree_bootstrap(ctx.integration_dir, ctx.config.project.worktree_bootstrap)
        for name, cmd in (
            ("build", ctx.config.project.build),
            ("lint", ctx.config.project.lint),
            ("offline_test", ctx.config.project.offline_test) if manifest.groups("test") else ("test", ctx.config.project.test),
        ):
            if cmd:
                chk = await ctx.cmd_runner.run_check(name, cmd, cwd=ctx.integration_dir)
                if not chk.passed:
                    failures.append(f"BASIC {name} failed (exit {chk.exit_code}): {chk.excerpt[:400]}")

        if failures:
            failure_text = "\n".join(failures)
            ctx.upsert_step("S2-BasicCheck", "stage2", status="FAILED")
            # If this was a PENDING_REVERIFY after manual rescue commit and STILL failed, escalate immediately!
            if ctx.extra_state.pop("is_manual_reverify", False):
                ctx.escalate(
                    "S2-BasicCheck",
                    "ESCALATED_CHECK_FAILED",
                    f"Re-verification after manual commit failed BASIC check:\n{failure_text[:800]}",
                )
            _, tripped = ctx.record_step_error("S2-BasicCheck", "stage2", failure_text, category="basic_check")
            if tripped or round_idx >= max_rework:
                ctx.escalate("S2-BasicCheck", "ESCALATED_CHECK_FAILED", f"BASIC check failed:\n{failure_text[:800]}")
            await _run_rework_round(ctx, round_idx + 1, failure_text, spec_summary)
            continue

        ctx.upsert_step("S2-BasicCheck", "stage2", status="COMPLETED")

        # 4. Diff Gate (Scope Guard + Diff Secret Scan + Test Regression Guard)
        changed_all = ctx.git.changed_files(ctx.run.base_commit_sha, "HEAD", ctx.integration_dir)
        # Check protected_paths across the entire base..HEAD range
        scope_protected = run_scope_guard(
            changed_all, ctx.config.project.protected_paths, ctx.run.run_slug, allow_spec_edit=True
        )
        # Check spec/* immutability strictly on downstream commits after plan-freeze/spec-freeze + SHA-256 verification
        plan_step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S2-PlanGate")
        downstream_base = (plan_step.commit_sha if plan_step and plan_step.commit_sha else ctx.run.base_commit_sha)
        changed_downstream = ctx.git.changed_files(downstream_base, "HEAD", ctx.integration_dir)
        scope_spec = run_scope_guard(
            changed_downstream, [], ctx.run.run_slug, allow_spec_edit=False
        )
        spec_tamper_errors: list[str] = []
        if ctx.artifacts.abs_path("spec", "spec-bundle.yaml").is_file():
            sb = ctx.artifacts.read_yaml("spec", "spec-bundle.yaml", SpecBundleArtifact)
            mismatched = ctx.artifacts.verify_digests(sb.files)
            if mismatched:
                spec_tamper_errors.append(f"Frozen spec SHA-256 mismatch: {', '.join(mismatched)}")

        secrets = run_diff_secret_scan(diff_u0)
        regression = run_test_regression_guard(diff_u0, ctx.config.project.test_file_patterns)

        diff_gate_reject = ctx.extra_state.pop("diff_gate_reject_feedback", "")
        if diff_gate_reject:
            await _run_rework_round(ctx, round_idx + 1, diff_gate_reject, spec_summary)
            continue

        current_head = ctx.git.get_head_sha(ctx.integration_dir)
        approved_diff_head = ctx.extra_state.get("approved_diff_gate_head")
        regression_errors = (
            []
            if (approved_diff_head and approved_diff_head == current_head)
            else list(regression.errors)
        )
        if regression.warnings:
            ctx.event_log.append(
                "step.updated",
                step_key="S2-DiffGate",
                payload={
                    "stage": "stage2",
                    "status": "RUNNING",
                    "message": "；".join(regression.warnings),
                },
            )

        diff_errors = scope_protected.errors + scope_spec.errors + spec_tamper_errors + secrets.errors + regression_errors
        if diff_errors:
            err_text = "\n".join(diff_errors)
            ctx.upsert_step("S2-DiffGate", "stage2", status="FAILED")
            _, tripped = ctx.record_step_error("S2-DiffGate", "stage2", err_text, category="diff_gate")
            if tripped or round_idx >= max_rework:
                only_regression = bool(regression_errors) and not (
                    scope_protected.errors or scope_spec.errors or spec_tamper_errors or secrets.errors
                )
                if only_regression and ctx.run.hitl_mode == "standard":
                    ctx.pause_hitl(
                        "S2-DiffGate",
                        [],
                        (
                            "检测到测试防退化告警（自动修复未能消除），请人工确认是否为合理调整：\n"
                            f"{err_text[:800]}"
                        ),
                        extra={
                            "kind": "confirm_diff_gate",
                            "diff_gate_errors": regression_errors,
                            "head_sha": current_head,
                        },
                    )
                ctx.escalate(
                    "S2-DiffGate",
                    "ESCALATED_CHECK_FAILED",
                    f"改动范围与安全检查未通过：\n{err_text[:800]}",
                )
            await _run_rework_round(ctx, round_idx + 1, err_text, spec_summary)
            continue

        ctx.extra_state.pop("approved_diff_gate_head", None)
        ctx.upsert_step("S2-DiffGate", "stage2", status="COMPLETED")
        action = await ensure_test_changes(ctx, manifest)
        if action.state == "rework":
            if round_idx >= max_rework:
                ctx.escalate("S2-ExternalChangeGate", "ESCALATED_CHECK_FAILED", action.message)
            await _run_rework_round(ctx, round_idx + 1, action.message, spec_summary)
            continue
        if manifest.groups("test") and action.state == "ready":
            result = await ctx.cmd_runner.run_check("test", ctx.config.project.test, cwd=ctx.integration_dir)
            await check_external_evidence(ctx, "S2-EnvironmentTest")
            if not result.passed:
                ctx.escalate("S2-EnvironmentTest", "ESCALATED_CHECK_FAILED", "Environment tests failed after external changes were applied")
            ctx.upsert_step("S2-EnvironmentTest", "stage2", status="COMPLETED")
        return manifest
    raise RuntimeError("Stage 2 gate exhausted without a result")


async def _run_rework_round(ctx: StageContext, round_num: int, failure_text: str, spec_summary: str) -> None:
    step_key = f"S2-Rework:{round_num}"
    try:
        adapter, resolved_role = ctx.resolve_role("coder")
    except (RoleResolutionError, SkillLoadError, ValueError) as exc:
        ctx.escalate(step_key, "ESCALATED_OTHER", str(exc))
        raise  # unreachable
    from_sha = ctx.git.get_head_sha(ctx.integration_dir)
    branch, wt_dir = ctx.git.create_task_worktree(
        ctx.run.run_slug,
        f"rework-{round_num}",
        from_sha=from_sha,
        bootstrap=ctx.config.project.worktree_bootstrap,
    )
    delegation = ctx.build_write_delegation(
        resolved_role=resolved_role,
        step_key=step_key,
        objective="Fix BASIC / Diff Gate failure",
        assembled=build_rework_prompt(failure_text, spec_summary, role=resolved_role),
        workspace_path=wt_dir,
        workspace_commit_sha=from_sha,
        attempt=round_num,
        trigger_reason="rework",
    )
    try:
        res = await ctx.runner.invoke(adapter, delegation)
    except (ReadOnlyCapabilityError, AdapterCapabilityError) as exc:
        ctx.git.remove_worktree(wt_dir, branch=branch, symlinks=ctx.config.project.worktree_bootstrap.symlinks)
        ctx.escalate(step_key, "ESCALATED_OTHER", str(exc))
        raise  # unreachable
    if res.record.exit_reason != ExitReason.SUCCEEDED:
        ctx.git.remove_worktree(wt_dir, branch=branch, symlinks=ctx.config.project.worktree_bootstrap.symlinks)
        ctx.escalate(step_key, "ESCALATED_OTHER", f"S2-Rework failed: {res.record.error_summary}")

    ctx.git.commit_all(wt_dir, subject=f"fix(af): rework round {round_num}", allow_empty=True)
    merge_id = new_id("mrg")
    ctx.upsert_step(step_key, "stage2", status="MERGING", pending_merge_id=merge_id)
    sha = ctx.git.squash_merge_to_integration(
        integration_dir=ctx.integration_dir,
        task_branch=branch,
        subject=f"fix(af): Stage 2 rework round {round_num}",
        trailers={
            "AgentForge-Run": ctx.run.run_id,
            "AgentForge-Cycle": str(ctx.run.current_cycle),
            "AgentForge-Merge-Id": merge_id,
            "AgentForge-Commit-Kind": "rework-squash",
            "AgentForge-Stage": "stage2",
            "AgentForge-Step": step_key,
            "AgentForge-Invocation": res.record.invocation_id,
            "AgentForge-Agent": adapter.cli_name,
        },
    )
    ctx.upsert_step(step_key, "stage2", status="COMPLETED", commit_sha=sha, pending_merge_id=None)
    ctx.git.remove_worktree(wt_dir, branch=branch, symlinks=ctx.config.project.worktree_bootstrap.symlinks)
