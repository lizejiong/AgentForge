"""Stage 2 orchestrator: Code Implementation with wave-based first-completed-first-merged execution (ChangeBundle)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import yaml

from agentforge.adapters.base import AdapterCapabilityError, ExitReason, ReadOnlyCapabilityError
from agentforge.config.roles import RoleResolutionError
from agentforge.config.skills import SkillLoadError
from agentforge.contracts.base import ArtifactHeader
from agentforge.contracts.impl import (
    ChangeBundleArtifact,
    CommandCheckResult,
    RepoBaselineArtifact,
    TaskDAGArtifact,
    TaskDAGPayload,
    TaskExecutionSummary,
    TaskItem,
)
from agentforge.contracts.spec import (
    DecisionEntry,
    DecisionsArtifact,
    QuestionsArtifact,
    SpecBundleArtifact,
)
from agentforge.kernel.gates import (
    run_diff_secret_scan,
    run_placeholder_check,
    run_plan_gate,
    run_scope_guard,
    run_test_regression_guard,
)
from agentforge.kernel.git_manager import MergeConflictError
from agentforge.kernel.store import new_id
from agentforge.prompts.assembler import extract_context_and_questions
from agentforge.prompts.stage2 import (
    build_merge_conflict_prompt,
    build_plan_dag_prompt,
    build_req_context_prompt,
    build_rework_prompt,
    build_task_coding_prompt,
)
from agentforge.stages.context import (
    StageContext,
    StagePauseSignal,
    invoke_readonly_isolated,
    invoke_structured_with_self_heal,
)


async def run_clarify_step(
    ctx: StageContext,
    lite: bool = True,
    stage_name: str = "stage2",
) -> DecisionsArtifact:
    """Lightweight clarification node used by `lite` entry mode."""
    q_step = "S2-LiteClarify"
    clarify_step = "S2-LiteClarifyDecision"

    q_path = ctx.artifacts.abs_path("spec", "questions.yaml")
    if not q_path.is_file():
        adapter, resolved_role = ctx.resolve_role("planner")
        ctx.upsert_step(q_step, stage_name, status="RUNNING")
        res = await invoke_readonly_isolated(
            ctx=ctx,
            role="planner",
            step_key=q_step,
            stage=stage_name,
            objective="Analyze repository context and produce clarification questions",
            assembled=build_req_context_prompt(
                ctx.requirement_text, lite=lite, image_paths=ctx.image_paths, role=resolved_role
            ),
            resolved_pair=(adapter, resolved_role),
        )
        if res.record.exit_reason != ExitReason.SUCCEEDED:
            ctx.escalate(q_step, "ESCALATED_OTHER", f"{q_step} failed: {res.record.error_summary}")

        repo_ctx_md, q_payload = extract_context_and_questions(res.text_output)
        ctx.artifacts.write_text("spec", "repo-context.md", repo_ctx_md or "# Repository Context\n")
        q_art = QuestionsArtifact(
            header=ArtifactHeader(
                artifact_id="REQ-QUESTIONS",
                artifact_type="questions",
                run_id=ctx.run.run_id,
                stage="stage2",
                producer=f"agent:{adapter.cli_name}:{q_step}",
            ),
            questions=q_payload.questions,
        )
        ctx.artifacts.write_yaml("spec", "questions.yaml", q_art)
        ctx.upsert_step(
            q_step,
            stage_name,
            status="COMPLETED",
            session_id=res.record.session_id,
            session_fingerprint=resolved_role.session_fingerprint,
        )

    q_art = ctx.artifacts.read_yaml("spec", "questions.yaml", QuestionsArtifact)

    d_path = ctx.artifacts.abs_path("spec", "decisions.yaml")
    if d_path.is_file():
        decisions = ctx.artifacts.read_yaml("spec", "decisions.yaml", DecisionsArtifact)
        ctx.upsert_step(clarify_step, stage_name, status="COMPLETED")
        return decisions

    if not q_art.questions:
        decisions = DecisionsArtifact(
            header=ArtifactHeader(
                artifact_id="REQ-DECISIONS",
                artifact_type="decisions",
                run_id=ctx.run.run_id,
                stage="stage2",
                producer="engine:kernel",
            ),
            decisions=[],
        )
        ctx.artifacts.write_yaml("spec", "decisions.yaml", decisions)
        ctx.upsert_step(clarify_step, stage_name, status="COMPLETED")
        return decisions

    if ctx.run.hitl_mode == "auto":
        unresolved_blockers = [q for q in q_art.questions if q.blocker and not q.recommended_option]
        if unresolved_blockers:
            ctx.pause_hitl(
                clarify_step,
                [ctx.artifacts.rel_path("spec", "questions.yaml")],
                f"Blocker clarification question(s) without recommended_option: {[q.id for q in unresolved_blockers]}",
                extra={"kind": "clarify"},
            )
        entries = [
            DecisionEntry(
                question_id=q.id,
                question=q.question,
                selected_option=q.recommended_option or (q.options[0].key if q.options else "default"),
                rationale="Auto-selected recommended option in auto HITL mode",
                auto_selected=True,
            )
            for q in q_art.questions
        ]
        decisions = DecisionsArtifact(
            header=ArtifactHeader(
                artifact_id="REQ-DECISIONS",
                artifact_type="decisions",
                run_id=ctx.run.run_id,
                stage="stage2",
                producer="engine:kernel",
            ),
            decisions=entries,
        )
        ctx.artifacts.write_yaml("spec", "decisions.yaml", decisions)
        ctx.upsert_step(clarify_step, stage_name, status="COMPLETED")
        return decisions

    ctx.pause_hitl(
        clarify_step,
        [ctx.artifacts.rel_path("spec", "questions.yaml")],
        "Clarification questions ready; awaiting user decisions.",
        extra={"kind": "clarify"},
    )
    raise RuntimeError("Unreachable")


async def _ingest_spec(ctx: StageContext) -> SpecBundleArtifact:
    """FR-S2-01: Validate existing SpecBundle or auto-wrap --lite / manual specification."""
    bundle_path = ctx.artifacts.abs_path("spec", "spec-bundle.yaml")
    if bundle_path.is_file():
        bundle = ctx.artifacts.read_yaml("spec", "spec-bundle.yaml", SpecBundleArtifact)
        mismatched = ctx.artifacts.verify_digests(bundle.files)
        if mismatched:
            ctx.escalate(
                "S2-IngestSpec",
                "ESCALATED_OTHER",
                f"SpecBundle SHA-256 mismatch on: {', '.join(mismatched)}. Restore files or re-run Stage 1.",
            )
        ctx.upsert_step("S2-IngestSpec", "stage2", status="COMPLETED")
        return bundle

    if ctx.run.entry_mode == "manual":
        spec_text = ctx.manual_spec_text.strip() or ctx.requirement_text.strip()
        if not spec_text:
            ctx.escalate("S2-IngestSpec", "ESCALATED_OTHER", "Manual implement mode requires specification text.")
        ctx.artifacts.write_text("spec", "manual-spec.md", spec_text + "\n")
        manual_rel = ctx.artifacts.rel_path("spec", "manual-spec.md")
        digests = ctx.artifacts.compute_digests([manual_rel])
        bundle = SpecBundleArtifact(
            header=ArtifactHeader(
                artifact_id="REQ-SPEC-MANUAL",
                artifact_type="spec_bundle",
                run_id=ctx.run.run_id,
                stage="stage2",
                status="frozen",
                producer="engine:kernel",
                derived_from=[manual_rel],
            ),
            source="manual",
            ac_source="tasks.yaml",
            requirement_summary=spec_text[:500],
            files=digests,
        )
        ctx.artifacts.write_yaml("spec", "spec-bundle.yaml", bundle)
        sha = ctx.git.commit_all(
            ctx.integration_dir,
            subject="docs(af): freeze manual specification bundle",
            trailers={
                "AgentForge-Run": ctx.run.run_id,
                "AgentForge-Cycle": str(ctx.run.current_cycle),
                "AgentForge-Commit-Kind": "spec-freeze",
                "AgentForge-Stage": "stage2",
                "AgentForge-Step": "S2-IngestSpec",
            },
            paths=[manual_rel, ctx.artifacts.rel_path("spec", "spec-bundle.yaml")],
        )
        ctx.upsert_step("S2-IngestSpec", "stage2", status="COMPLETED", commit_sha=sha)
        return bundle

    if ctx.run.entry_mode == "lite":
        # Optional 1-round quick clarify via unified Clarify node
        await run_clarify_step(ctx, lite=True, stage_name="stage2")
        spec_files = [
            ctx.artifacts.rel_path("spec", f)
            for f in ("repo-context.md", "decisions.yaml")
            if ctx.artifacts.abs_path("spec", f).is_file()
        ]
        digests = ctx.artifacts.compute_digests(spec_files)
        bundle = SpecBundleArtifact(
            header=ArtifactHeader(
                artifact_id="REQ-SPEC-LITE",
                artifact_type="spec_bundle",
                run_id=ctx.run.run_id,
                stage="stage2",
                status="frozen",
                producer="engine:kernel",
                derived_from=spec_files,
            ),
            source="lite",
            ac_source="tasks.yaml",
            requirement_summary=ctx.requirement_text[:500],
            files=digests,
        )
        ctx.artifacts.write_yaml("spec", "spec-bundle.yaml", bundle)
        commit_paths = spec_files + [ctx.artifacts.rel_path("spec", "spec-bundle.yaml")]
        if ctx.artifacts.abs_path("spec", "questions.yaml").is_file():
            commit_paths.append(ctx.artifacts.rel_path("spec", "questions.yaml"))
        sha = ctx.git.commit_all(
            ctx.integration_dir,
            subject="docs(af): freeze --lite specification bundle",
            trailers={
                "AgentForge-Run": ctx.run.run_id,
                "AgentForge-Cycle": str(ctx.run.current_cycle),
                "AgentForge-Commit-Kind": "spec-freeze",
                "AgentForge-Stage": "stage2",
                "AgentForge-Step": "S2-IngestSpec",
            },
            paths=commit_paths,
        )
        ctx.upsert_step("S2-IngestSpec", "stage2", status="COMPLETED", commit_sha=sha)
        return bundle

    ctx.escalate("S2-IngestSpec", "ESCALATED_OTHER", "Missing SpecBundle for Stage 2.")
    raise RuntimeError("Unreachable")


async def _run_baseline(ctx: StageContext) -> RepoBaselineArtifact:
    """FR-S2-02: Run baseline build/lint/test on base_commit_sha before touching code."""
    step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S2-Baseline")
    baseline_path = ctx.artifacts.abs_path("impl", "repo-baseline.yaml")
    if step and step.status == "COMPLETED" and baseline_path.is_file():
        return ctx.artifacts.read_yaml("impl", "repo-baseline.yaml", RepoBaselineArtifact)

    ctx.upsert_step("S2-Baseline", "stage2", status="RUNNING")
    checks: list[CommandCheckResult] = []
    # Ensure dependency bootstrap is applied on integration worktree before running baseline commands
    ctx.git.ensure_worktree_bootstrap(ctx.integration_dir, ctx.config.project.worktree_bootstrap)
    for name, cmd in (
        ("build", ctx.config.project.build),
        ("lint", ctx.config.project.lint),
        ("test", ctx.config.project.test),
    ):
        if cmd:
            res = await ctx.cmd_runner.run_check(name, cmd, cwd=ctx.integration_dir)
            checks.append(res)

    failed = [c for c in checks if not c.passed]
    healthy = len(failed) == 0
    failure_summary = (
        "; ".join(
            f"[{ctx.repo_root.name}] {c.name} (`{c.command}`) exited {c.exit_code}: {c.excerpt[:200]}"
            for c in failed
        )
        if failed
        else None
    )

    baseline = RepoBaselineArtifact(
        header=ArtifactHeader(
            artifact_id="VER-BASELINE",
            artifact_type="repo_baseline",
            run_id=ctx.run.run_id,
            stage="stage2",
            status="frozen" if healthy else "draft",
            producer="engine:kernel",
        ),
        base_commit_sha=ctx.run.base_commit_sha,
        orig_branch=ctx.run.orig_branch,
        healthy=healthy,
        checks=checks,
        failure_summary=failure_summary,
    )
    ctx.artifacts.write_yaml("impl", "repo-baseline.yaml", baseline)

    if not healthy:
        ctx.upsert_step("S2-Baseline", "stage2", status="FAILED")
        ctx.escalate(
            "S2-Baseline",
            "ESCALATED_CHECK_FAILED",
            f"Repository baseline is unhealthy before coding started: {failure_summary}",
        )

    ctx.upsert_step("S2-Baseline", "stage2", status="COMPLETED")
    return baseline


def _build_spec_summary(ctx: StageContext, bundle: SpecBundleArtifact) -> str:
    parts = [f"Requirement: {bundle.requirement_summary}"]
    if bundle.source == "requirement":
        spec_path = ctx.artifacts.rel_path("spec", "prd.md")
        context_path = ctx.artifacts.rel_path("spec", "context.md")
        parts.append(f"Read the complete approved specification at `{spec_path}` and its source excerpts and contracts at `{context_path}`. Follow the frozen AC identifiers from the specification.")
    if ctx.reference_paths:
        parts.append("Read-only repository snapshots:\n" + "\n".join(f"- {repo}: {path}" for repo, path in ctx.reference_paths.items()))
    if ctx.image_paths:
        parts.append(
            "Reference screenshots/images (inspect directly via Read tool or multimodal input):\n"
            + "\n".join(f"- {path}" for path in ctx.image_paths)
        )
    for fname in ("prd.md", "td.md", "manual-spec.md", "decisions.yaml"):
        p = ctx.artifacts.abs_path("spec", fname)
        if p.is_file():
            parts.append(f"--- {fname} ---\n" + p.read_text(encoding="utf-8")[:5000])
    return "\n\n".join(parts)


async def _plan_and_gate(ctx: StageContext, bundle: SpecBundleArtifact, spec_summary: str) -> TaskDAGArtifact:
    """FR-S2-03 & FR-S2-04: Plan Task DAG, run deterministic Plan Gate (and re-run after manual HITL edits!)."""
    gate_step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S2-PlanGate")
    tasks_path = ctx.artifacts.abs_path("impl", "tasks.yaml")
    if gate_step and gate_step.status == "COMPLETED" and tasks_path.is_file():
        return ctx.artifacts.read_yaml("impl", "tasks.yaml", TaskDAGArtifact)

    require_tasks_acs = bundle.ac_source == "tasks.yaml"
    plan_feedback = ctx.extra_state.pop("plan_reject_feedback", "")
    adapter, resolved_role = ctx.resolve_role("planner")

    # Generate tasks.yaml if not yet drafted, from an earlier cycle, OR explicitly rejected with feedback
    stale_cycle_plan = False
    if tasks_path.is_file():
        try:
            existing_dag = ctx.artifacts.read_yaml("impl", "tasks.yaml", TaskDAGArtifact)
            if existing_dag.header.version < ctx.run.current_cycle:
                stale_cycle_plan = True
        except Exception:
            pass

    if not tasks_path.is_file() or stale_cycle_plan or plan_feedback:
        max_retries = ctx.config.guardrails.max_plan_gate_retries
        plan_step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S2-Plan")
        plan_sid = plan_step.session_id if plan_step else None
        feedback = plan_feedback

        # Collect previously completed task IDs from earlier cycles if rolling back
        prev_ids = [
            s.step_key.split(":", 1)[1]
            for s in ctx.store.list_steps(ctx.run.run_id)
            if s.cycle < ctx.run.current_cycle and s.step_key.startswith("S2-Task:") and s.status == "COMPLETED"
        ]

        for attempt in range(max_retries + 1):
            trigger = (
                "human_reject"
                if (attempt == 0 and plan_feedback)
                else ("initial" if attempt == 0 else "plan_retry")
            )
            payload, res = await invoke_structured_with_self_heal(
                ctx=ctx,
                role="planner",
                step_key="S2-Plan",
                stage="stage2",
                objective="Design implementation Task DAG",
                assembled=build_plan_dag_prompt(
                    spec_summary=spec_summary,
                    required_acs=bundle.required_acs,
                    require_tasks_acs=require_tasks_acs,
                    existing_task_ids=prev_ids,
                    feedback=feedback,
                    role=resolved_role,
                ),
                payload_model=TaskDAGPayload,
                session_id=plan_sid,
                trigger_reason=trigger,
                resolved_pair=(adapter, resolved_role),
            )
            plan_sid = res.record.session_id or plan_sid
            dag = TaskDAGArtifact(
                header=ArtifactHeader(
                    artifact_id=f"TASK-DAG-C{ctx.run.current_cycle}",
                    artifact_type="task_dag",
                    run_id=ctx.run.run_id,
                    stage="stage2",
                    version=ctx.run.current_cycle,
                    status="draft",
                    producer=f"agent:{adapter.cli_name}:S2-Plan",
                ),
                summary=payload.summary,
                ac_frozen=False,
                acceptance_criteria=payload.acceptance_criteria,
                tasks=[t.model_copy(update={"self_check_cmd": None}) for t in payload.tasks],
            )
            gate_res = run_plan_gate(
                dag,
                required_acs=bundle.required_acs,
                require_tasks_acs=require_tasks_acs,
            )
            ctx.artifacts.write_yaml("impl", "tasks.yaml", dag)
            if gate_res.passed:
                ctx.upsert_step(
                    "S2-Plan",
                    "stage2",
                    status="COMPLETED",
                    session_id=plan_sid,
                    session_fingerprint=resolved_role.session_fingerprint,
                )
                break

            err_msg = "; ".join(gate_res.errors)
            _, tripped = ctx.record_step_error("S2-Plan", "stage2", err_msg, category="plan_gate")
            if tripped or attempt >= max_retries:
                ctx.escalate("S2-PlanGate", "ESCALATED_CHECK_FAILED", f"Plan Gate failed: {err_msg}")
            feedback = f"Plan Gate rejected your plan with errors:\n{err_msg}\nFix all errors."

    # Always reload & re-run FULL Plan Gate on current tasks.yaml (enforces TD §7.1 check on user-edited drafts!)
    try:
        dag = ctx.artifacts.read_yaml("impl", "tasks.yaml", TaskDAGArtifact)
    except Exception as exc:
        if ctx.run.hitl_mode == "standard":
            ctx.pause_hitl(
                "S2-PlanGate",
                [ctx.artifacts.rel_path("impl", "tasks.yaml")],
                f"tasks.yaml schema error after manual edit: {exc}",
                extra={"kind": "approve_plan", "validation_errors": [str(exc)]},
            )
        ctx.escalate("S2-PlanGate", "ESCALATED_CHECK_FAILED", f"tasks.yaml schema error: {exc}")

    gate_res = run_plan_gate(dag, required_acs=bundle.required_acs, require_tasks_acs=require_tasks_acs)
    if not gate_res.passed:
        err_msg = "; ".join(gate_res.errors)
        if ctx.run.hitl_mode == "standard":
            ctx.pause_hitl(
                "S2-PlanGate",
                [ctx.artifacts.rel_path("impl", "tasks.yaml")],
                f"Plan Gate blocked leaving approval gate (fix draft or reject): {err_msg}",
                extra={"kind": "approve_plan", "validation_errors": gate_res.errors},
            )
        ctx.escalate("S2-PlanGate", "ESCALATED_CHECK_FAILED", f"Plan Gate failed: {err_msg}")

    # Standard mode HITL approval unless --skip-plan-approval or already approved
    if (
        ctx.run.hitl_mode == "standard"
        and not ctx.skip_plan_approval
        and not ctx.extra_state.pop("plan_approved", False)
    ):
        ctx.pause_hitl(
            "S2-PlanGate",
            [ctx.artifacts.rel_path("impl", "tasks.yaml")],
            "Task DAG passed Plan Gate and is ready for approval.",
            extra={"kind": "approve_plan"},
        )

    # Freeze tasks.yaml (and freeze ACs for --lite / manual mode), render tasks.md, commit plan-freeze
    dag.header.status = "frozen"
    if require_tasks_acs:
        dag.ac_frozen = True
    ctx.artifacts.write_yaml("impl", "tasks.yaml", dag)
    ctx.artifacts.write_text("impl", "tasks.md", ctx.artifacts.render_tasks_md(dag))

    commit_paths = [
        ctx.artifacts.rel_path("impl", "tasks.yaml"),
        ctx.artifacts.rel_path("impl", "tasks.md"),
    ]
    if ctx.artifacts.abs_path("impl", "repo-baseline.yaml").is_file():
        commit_paths.append(ctx.artifacts.rel_path("impl", "repo-baseline.yaml"))

    sha = ctx.git.commit_all(
        ctx.integration_dir,
        subject=f"docs(af): freeze Stage 2 Task DAG plan (cycle {ctx.run.current_cycle})",
        trailers={
            "AgentForge-Run": ctx.run.run_id,
            "AgentForge-Cycle": str(ctx.run.current_cycle),
            "AgentForge-Commit-Kind": "plan-freeze",
            "AgentForge-Stage": "stage2",
            "AgentForge-Step": "S2-PlanGate",
        },
        paths=commit_paths,
    )
    ctx.upsert_step("S2-PlanGate", "stage2", status="COMPLETED", commit_sha=sha)
    return dag


async def _execute_single_task(
    ctx: StageContext,
    task: TaskItem,
    spec_summary: str,
    merge_lock: asyncio.Lock,
) -> TaskExecutionSummary:
    """Execute one Stage 2 task in an isolated worktree, self-check, and immediately squash-merge on pass."""
    step_key = f"S2-Task:{task.id}"
    adapter, resolved_role = ctx.resolve_role("coder")
    existing = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, step_key)

    # Already completed (e.g. from prior wave execution or crash recovery) -> skip!
    if existing and existing.status == "COMPLETED":
        return TaskExecutionSummary(
            task_id=task.id,
            wave=task.wave or 1,
            agent=adapter.cli_name,
            status="completed",
            commit_sha=existing.commit_sha,
            self_check_passed=True,
        )

    import time
    t0 = time.monotonic()
    ctx.check_cancel()

    # Check if this task is PENDING_REVERIFY after manual task-side conflict resolution!
    is_conflict_reverify = existing is not None and existing.status == "PENDING_REVERIFY"
    wt_dir = ctx.git.task_worktree_dir(ctx.run.run_slug, task.id)
    task_branch = ctx.git.task_branch_name(ctx.run.run_slug, task.id)

    if is_conflict_reverify and wt_dir.exists():
        # Re-run task self-check on the manually resolved task worktree before merging!
        ok, err_out = await _run_task_self_check(ctx, task, wt_dir)
        if not ok:
            ctx.upsert_step(step_key, "stage2", status="FAILED")
            raise _TaskFailure(task.id, f"Re-verification of conflict-resolved {task.id} failed: {err_out}")
        commit_sha = await _merge_task_into_integration(ctx, task, step_key, task_branch, wt_dir, adapter.cli_name, merge_lock)
        return TaskExecutionSummary(
            task_id=task.id,
            wave=task.wave or 1,
            agent=adapter.cli_name,
            status="completed",
            commit_sha=commit_sha,
            changed_files=task.expected_files,
            self_check_passed=True,
            duration_ms=int((time.monotonic() - t0) * 1000),
        )

    # Normal execution: open fresh task worktree from latest integration HEAD + dependency bootstrap
    from_sha = ctx.git.get_head_sha(ctx.integration_dir)
    task_branch, wt_dir = ctx.git.create_task_worktree(
        ctx.run.run_slug,
        task.id,
        from_sha=from_sha,
        bootstrap=ctx.config.project.worktree_bootstrap,
    )

    task_yaml = yaml.safe_dump(task.model_dump(mode="json"), sort_keys=False, allow_unicode=True)
    max_heal = ctx.config.guardrails.max_task_self_heal
    sid: str | None = None
    error_fb = ""
    last_inv_id = ""

    for attempt in range(max_heal + 1):
        ctx.check_cancel()
        ctx.upsert_step(
            step_key,
            "stage2",
            status="RUNNING",
            attempt=attempt + 1,
            session_id=sid,
            session_fingerprint=resolved_role.session_fingerprint,
        )

        delegation = ctx.build_write_delegation(
            resolved_role=resolved_role,
            step_key=step_key,
            task_id=task.id,
            objective=task.objective,
            assembled=build_task_coding_prompt(task_yaml, spec_summary, error_feedback=error_fb, role=resolved_role),
            workspace_path=wt_dir,
            workspace_commit_sha=from_sha,
            session_id_to_resume=sid,
            attempt=attempt + 1,
            trigger_reason="initial" if attempt == 0 else "self_heal",
        )

        def _on_sid(new_sid: str) -> None:
            ctx.upsert_step(
                step_key,
                "stage2",
                status="RUNNING",
                session_id=new_sid,
                session_fingerprint=resolved_role.session_fingerprint,
            )

        try:
            res = await ctx.runner.invoke(adapter, delegation, on_session_id=_on_sid)
        except (ReadOnlyCapabilityError, AdapterCapabilityError, RoleResolutionError, SkillLoadError) as exc:
            ctx.upsert_step(step_key, "stage2", status="FAILED")
            raise _TaskFailure(task.id, str(exc)) from exc
        sid = res.record.session_id or sid
        last_inv_id = res.record.invocation_id

        if res.record.exit_reason == ExitReason.CANCELED:
            if not res.cleanup_confirmed:
                ctx.run = ctx.store.update_run(
                    ctx.run.run_id,
                    status="CANCEL_PENDING_CLEANUP",
                    pause_context={"remaining_pids": res.remaining_dir_pids, "worktree_path": str(wt_dir)},
                )
                raise StagePauseSignal("CANCEL_PENDING_CLEANUP", "CANCEL_PENDING_CLEANUP", "任务已停止调度，进程清理待确认")
            ctx.git.remove_worktree(wt_dir, branch=task_branch, symlinks=ctx.config.project.worktree_bootstrap.symlinks)
            raise StagePauseSignal("CANCELED", "USER_CANCELED", "Run canceled during task execution.")

        if res.record.exit_reason != ExitReason.SUCCEEDED:
            err = res.record.error_summary or f"Task agent exited {res.record.exit_reason.value}"
            _, tripped = ctx.record_step_error(step_key, "stage2", err, category="task_agent")
            if tripped or attempt >= max_heal:
                ctx.upsert_step(step_key, "stage2", status="FAILED")
                raise _TaskFailure(task.id, err)
            error_fb = err
            continue

        # Run task self-check inside worktree
        ok, err_out = await _run_task_self_check(ctx, task, wt_dir)
        if ok:
            # Commit task worktree changes on temporary branch before squash merging
            ctx.git.commit_all(wt_dir, subject=f"wip(af): {task.id} {task.title}", allow_empty=True)
            break

        _, tripped = ctx.record_step_error(step_key, "stage2", err_out, category="task_self_check")
        if tripped or attempt >= max_heal:
            ctx.upsert_step(step_key, "stage2", status="FAILED")
            raise _TaskFailure(task.id, f"Task {task.id} self-check failed: {err_out[:500]}")
        error_fb = err_out

    # Self-check passed! Immediately acquire integration merge lock and squash-merge (first-completed-first-merged!)
    commit_sha = await _merge_task_into_integration(
        ctx, task, step_key, task_branch, wt_dir, adapter.cli_name, merge_lock, invocation_id=last_inv_id
    )
    return TaskExecutionSummary(
        task_id=task.id,
        wave=task.wave or 1,
        agent=adapter.cli_name,
        status="completed",
        commit_sha=commit_sha,
        changed_files=task.expected_files,
        self_check_passed=True,
        duration_ms=int((time.monotonic() - t0) * 1000),
    )


async def _run_task_self_check(ctx: StageContext, task: TaskItem, wt_dir: Path) -> tuple[bool, str]:
    # Deterministic engineering rule: always use repository/org configured test entry, never AI-suggested overrides.
    cmd = ctx.config.project.effective_self_check()
    if not cmd:
        return True, ""
    res = await ctx.cmd_runner.run_check(f"self_check:{task.id}", cmd, cwd=wt_dir)
    if not res.passed:
        header = f"[{ctx.repo_root.name}] 自检命令失败：`{cmd}` (exit_code={res.exit_code})\n"
        return False, header + res.excerpt
    return True, ""


async def _merge_task_into_integration(
    ctx: StageContext,
    task: TaskItem,
    step_key: str,
    task_branch: str,
    wt_dir: Path,
    agent_name: str,
    merge_lock: asyncio.Lock,
    invocation_id: str = "",
) -> str:
    """Three-step atomic crash-safe merge:
    1. SQLite MERGING + pending_merge_id
    2. Git squash merge with AgentForge-Merge-Id trailer (on conflict -> resolve in task worktree!)
    3. SQLite COMPLETED + commit_sha + clear pending_merge_id + remove task worktree
    """
    async with merge_lock:
        merge_id = new_id("mrg")
        ctx.upsert_step(step_key, "stage2", status="MERGING", pending_merge_id=merge_id)

        trailers = {
            "AgentForge-Run": ctx.run.run_id,
            "AgentForge-Cycle": str(ctx.run.current_cycle),
            "AgentForge-Merge-Id": merge_id,
            "AgentForge-Commit-Kind": "task-squash",
            "AgentForge-Stage": "stage2",
            "AgentForge-Step": step_key,
            "AgentForge-Task": task.id,
            "AgentForge-Invocation": invocation_id,
            "AgentForge-Agent": agent_name,
        }
        subject = f"feat(af): implement {task.id} {task.title}"

        try:
            commit_sha = ctx.git.squash_merge_to_integration(
                integration_dir=ctx.integration_dir,
                task_branch=task_branch,
                subject=subject,
                trailers=trailers,
            )
        except MergeConflictError as conflict:
            # TD §5.1: integration is already cleanly rolled back! Resolve conflict inside TASK worktree!
            commit_sha = await _resolve_conflict_in_task_worktree(
                ctx=ctx,
                task=task,
                step_key=step_key,
                task_branch=task_branch,
                wt_dir=wt_dir,
                conflicted_files=conflict.conflicted_files,
                subject=subject,
                trailers=trailers,
            )

        # Optional test hook for simulating crash AFTER git commit and BEFORE SQLite UPDATE!
        if ctx.post_merge_commit_hook is not None:
            ctx.post_merge_commit_hook(step_key, commit_sha)

        ctx.upsert_step(
            step_key,
            "stage2",
            status="COMPLETED",
            commit_sha=commit_sha,
            pending_merge_id=None,
        )
        ctx.git.remove_worktree(
            wt_dir,
            branch=task_branch,
            symlinks=ctx.config.project.worktree_bootstrap.symlinks,
            check_occupancy=True,
        )
        ctx.event_log.append(
            "task.merged",
            payload={"task_id": task.id, "commit_sha": commit_sha, "merge_id": merge_id},
            step_key=step_key,
        )
        return commit_sha


async def _resolve_conflict_in_task_worktree(
    ctx: StageContext,
    task: TaskItem,
    step_key: str,
    task_branch: str,
    wt_dir: Path,
    conflicted_files: list[str],
    subject: str,
    trailers: dict[str, str],
) -> str:
    """Resolve conflict inside the task worktree via S2-Merge (max 1 retry), else ESCALATED_CONFLICT preserving worktree."""
    integ_head = ctx.git.get_head_sha(ctx.integration_dir)
    clean_merge = ctx.git.start_task_side_conflict_merge(wt_dir, integ_head)

    if not clean_merge:
        if ctx.config.guardrails.max_merge_conflict_retries < 1:
            ctx.upsert_step(step_key, "stage2", status="FAILED", pending_merge_id=None)
            ctx.escalate(
                step_key,
                "ESCALATED_CONFLICT",
                f"Merge conflict in {task.id} ({conflicted_files}). Task worktree preserved for manual resolution.",
                extra={"task_id": task.id, "step_key": step_key, "worktree_path": str(wt_dir), "conflicted_files": conflicted_files},
            )

        merge_step_key = f"S2-Merge:{task.id}"
        try:
            adapter, resolved_role = ctx.resolve_role("fixer")
            delegation = ctx.build_write_delegation(
                resolved_role=resolved_role,
                step_key=merge_step_key,
                task_id=task.id,
                objective=f"Resolve merge conflicts for {task.id}",
                assembled=build_merge_conflict_prompt(task.id, conflicted_files, role=resolved_role),
                workspace_path=wt_dir,
                workspace_commit_sha=integ_head,
                trigger_reason="conflict",
                include_references=False,
            )
            res = await ctx.runner.invoke(adapter, delegation)
        except (ReadOnlyCapabilityError, AdapterCapabilityError, RoleResolutionError, SkillLoadError) as exc:
            ctx.upsert_step(step_key, "stage2", status="FAILED", pending_merge_id=None)
            ctx.escalate(
                step_key,
                "ESCALATED_CONFLICT",
                f"Conflict resolver unavailable for {task.id}: {exc}",
                extra={"task_id": task.id, "step_key": step_key, "worktree_path": str(wt_dir)},
            )
            raise  # unreachable
        if res.record.exit_reason != ExitReason.SUCCEEDED:
            ctx.upsert_step(step_key, "stage2", status="FAILED", pending_merge_id=None)
            ctx.escalate(
                step_key,
                "ESCALATED_CONFLICT",
                f"Automatic conflict resolution failed for {task.id}. Task worktree preserved at {wt_dir}.",
                extra={"task_id": task.id, "step_key": step_key, "worktree_path": str(wt_dir)},
            )

        # Verify no conflict markers remain and commit resolution inside task worktree
        ctx.git.commit_all(wt_dir, subject=f"merge(af): resolve conflicts for {task.id}", allow_empty=True)

    # Re-run task self-check after merging integration into task worktree
    ok, err_out = await _run_task_self_check(ctx, task, wt_dir)
    if not ok:
        ctx.upsert_step(step_key, "stage2", status="FAILED", pending_merge_id=None)
        ctx.escalate(
            step_key,
            "ESCALATED_CONFLICT",
            f"Self-check failed after conflict resolution in {task.id}: {err_out[:400]}. Worktree preserved.",
            extra={"task_id": task.id, "step_key": step_key, "worktree_path": str(wt_dir)},
        )

    # Now retry squash merge onto clean integration
    try:
        return ctx.git.squash_merge_to_integration(
            integration_dir=ctx.integration_dir,
            task_branch=task_branch,
            subject=subject,
            trailers=trailers,
        )
    except MergeConflictError:
        ctx.upsert_step(step_key, "stage2", status="FAILED", pending_merge_id=None)
        ctx.escalate(
            step_key,
            "ESCALATED_CONFLICT",
            f"Persistent merge conflict for {task.id}. Task worktree preserved for manual resolution.",
            extra={"task_id": task.id, "step_key": step_key, "worktree_path": str(wt_dir)},
        )
        raise RuntimeError("Unreachable")


class _TaskFailure(RuntimeError):
    def __init__(self, task_id: str, reason: str) -> None:
        super().__init__(reason)
        self.task_id = task_id
        self.reason = reason


async def _run_basic_and_diff_gates(ctx: StageContext, dag: TaskDAGArtifact, spec_summary: str) -> None:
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
            ("test", ctx.config.project.test),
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
                        kind="confirm_diff_gate",
                        message=(
                            "检测到测试防退化告警（自动修复未能消除），请人工确认是否为合理调整：\n"
                            f"{err_text[:800]}"
                        ),
                        extra={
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
        return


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


async def run_stage2(ctx: StageContext) -> ChangeBundleArtifact:
    """Execute Stage 2: IngestSpec -> Baseline -> PlanDAG -> PlanGate -> WaveCoding/Merge -> BASIC -> DiffGate -> PublishChange."""
    ctx.run = ctx.store.update_run(ctx.run.run_id, current_stage="stage2")
    ctx.event_log.append("stage.started", payload={"stage": "stage2", "cycle": ctx.run.current_cycle})

    pub_step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S2-PublishChange")
    if pub_step and pub_step.status == "COMPLETED" and ctx.artifacts.abs_path("impl", "change-bundle.yaml").is_file():
        return ctx.artifacts.read_yaml("impl", "change-bundle.yaml", ChangeBundleArtifact)

    bundle = await _ingest_spec(ctx)
    await _run_baseline(ctx)
    spec_summary = _build_spec_summary(ctx, bundle)
    dag = await _plan_and_gate(ctx, bundle, spec_summary)

    # Wave-by-wave execution with first-completed-first-merged inside each wave
    waves: dict[int, list[TaskItem]] = {}
    for t in dag.tasks:
        waves.setdefault(t.wave or 1, []).append(t)

    sem = asyncio.Semaphore(ctx.config.guardrails.max_parallel_worktrees)
    merge_lock = asyncio.Lock()
    summaries: list[TaskExecutionSummary] = []

    for wave_num in sorted(waves):
        ctx.check_cancel()
        wave_tasks = waves[wave_num]
        ctx.event_log.append(
            "wave.started",
            payload={"wave": wave_num, "tasks": [t.id for t in wave_tasks]},
        )

        async def _bounded_run(t: TaskItem) -> TaskExecutionSummary:
            async with sem:
                return await _execute_single_task(ctx, t, spec_summary, merge_lock)

        results = await asyncio.gather(*(_bounded_run(t) for t in wave_tasks), return_exceptions=True)

        wave_failures: list[_TaskFailure] = []
        pause_signal: StagePauseSignal | None = None
        fatal_exc: BaseException | None = None
        for r in results:
            if isinstance(r, StagePauseSignal):
                pause_signal = r
            elif isinstance(r, _TaskFailure):
                wave_failures.append(r)
            elif isinstance(r, BaseException):
                fatal_exc = r
            else:
                summaries.append(r)

        if fatal_exc is not None:
            raise fatal_exc
        if pause_signal is not None:
            raise pause_signal

        # PRD v1.2.4 / TD v1.1.2: If ANY task in the wave failed, already-merged tasks are KEPT,
        # but the next wave MUST NOT start and the run CANNOT be delivered!
        if wave_failures:
            msg = "; ".join(f"{f.task_id}: {f.reason}" for f in wave_failures)
            ctx.event_log.append(
                "wave.failed",
                payload={"wave": wave_num, "failed_tasks": [f.task_id for f in wave_failures]},
            )
            ctx.escalate(
                f"S2-Wave:{wave_num}",
                "ESCALATED_CHECK_FAILED",
                f"Wave {wave_num} had task failure(s); completed tasks in this wave remain merged, next wave blocked: {msg}",
                extra={"wave": wave_num, "failed_tasks": [f.task_id for f in wave_failures]},
            )

        ctx.event_log.append("wave.completed", payload={"wave": wave_num})

    # FR-S2-06 & FR-S2-07: BASIC check + Diff Gate
    await _run_basic_and_diff_gates(ctx, dag, spec_summary)

    # FR-S2-08: Freeze submitted_commit_sha & publish ChangeBundle
    submitted_sha = ctx.git.get_head_sha(ctx.integration_dir)
    changed_files = ctx.git.changed_files(ctx.run.base_commit_sha, submitted_sha, ctx.integration_dir)
    impl_files = [
        ctx.artifacts.rel_path("impl", f)
        for f in ("repo-baseline.yaml", "tasks.yaml", "tasks.md")
        if ctx.artifacts.abs_path("impl", f).is_file()
    ]
    change_bundle = ChangeBundleArtifact(
        header=ArtifactHeader(
            artifact_id=f"VER-CHANGE-C{ctx.run.current_cycle}",
            artifact_type="change_bundle",
            run_id=ctx.run.run_id,
            stage="stage2",
            version=ctx.run.current_cycle,
            status="frozen",
            producer="engine:kernel",
            derived_from=impl_files,
        ),
        base_commit_sha=ctx.run.base_commit_sha,
        submitted_commit_sha=submitted_sha,
        integration_branch=ctx.run.integration_branch,
        tasks=summaries,
        changed_files=changed_files,
        files=ctx.artifacts.compute_digests(impl_files),
    )
    ctx.artifacts.write_yaml("impl", "change-bundle.yaml", change_bundle)
    ctx.artifacts.write_text("impl", "diff-summary.md", ctx.artifacts.render_diff_summary_md(change_bundle))

    freeze_sha = ctx.git.commit_all(
        ctx.integration_dir,
        subject=f"docs(af): freeze Stage 2 ChangeBundle (cycle {ctx.run.current_cycle})",
        trailers={
            "AgentForge-Run": ctx.run.run_id,
            "AgentForge-Cycle": str(ctx.run.current_cycle),
            "AgentForge-Commit-Kind": "change-freeze",
            "AgentForge-Stage": "stage2",
            "AgentForge-Step": "S2-PublishChange",
        },
        paths=[
            ctx.artifacts.rel_path("impl", "change-bundle.yaml"),
            ctx.artifacts.rel_path("impl", "diff-summary.md"),
        ],
    )
    ctx.run = ctx.store.update_run(ctx.run.run_id, submitted_commit_sha=submitted_sha)
    ctx.upsert_step("S2-PublishChange", "stage2", status="COMPLETED", commit_sha=freeze_sha)
    ctx.event_log.append("stage.completed", payload={"stage": "stage2", "submitted_commit_sha": submitted_sha})
    return change_bundle
