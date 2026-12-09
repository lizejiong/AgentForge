"""Stage 1 orchestrator: Specification & Design (SpecBundle)."""

from __future__ import annotations

import yaml

from agentforge.adapters.base import ExitReason
from agentforge.contracts.base import ArtifactHeader
from agentforge.contracts.spec import (
    DecisionEntry,
    DecisionsArtifact,
    QuestionsArtifact,
    SpecBundleArtifact,
    TDVerificationArtifact,
    TDVerificationPayload,
    validate_prd_markdown,
    validate_td_markdown,
)
from agentforge.stages.prompts import (
    StageContext,
    build_draft_prd_prompt,
    build_gen_td_prompt,
    build_req_context_prompt,
    build_verify_td_prompt,
    extract_context_and_questions,
    invoke_readonly_isolated,
    invoke_structured_with_self_heal,
)


async def run_clarify_step(
    ctx: StageContext,
    lite: bool = False,
    stage_name: str = "stage1",
) -> DecisionsArtifact:
    """Unified Clarify node (FR-S1-02) shared by Stage 1 and --lite fast path."""
    q_step = "S1-ReqContext" if not lite else "S2-LiteClarify"
    clarify_step = "S1-Clarify" if not lite else "S2-LiteClarifyDecision"

    # 1. Generate questions if not already drafted
    q_path = ctx.artifacts.abs_path("spec", "questions.yaml")
    if not q_path.is_file():
        adapter = ctx.get_agent("default")
        ctx.upsert_step(q_step, stage_name, status="RUNNING")
        res = await invoke_readonly_isolated(
            ctx=ctx,
            adapter=adapter,
            step_key=q_step,
            stage=stage_name,
            objective="Analyze repository context and produce clarification questions",
            prompt=build_req_context_prompt(
                ctx.requirement_text, lite=lite, image_paths=ctx.image_paths
            ),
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
                stage="stage1",
                producer=f"agent:{adapter.cli_name}:{q_step}",
            ),
            questions=q_payload.questions,
        )
        ctx.artifacts.write_yaml("spec", "questions.yaml", q_art)
        ctx.upsert_step(q_step, stage_name, status="COMPLETED", session_id=res.record.session_id)

    q_art = ctx.artifacts.read_yaml("spec", "questions.yaml", QuestionsArtifact)

    # 2. Check if decisions.yaml already exists (submitted by user via CLI or Web)
    d_path = ctx.artifacts.abs_path("spec", "decisions.yaml")
    if d_path.is_file():
        decisions = ctx.artifacts.read_yaml("spec", "decisions.yaml", DecisionsArtifact)
        ctx.upsert_step(clarify_step, stage_name, status="COMPLETED")
        return decisions

    # No questions -> produce empty decisions immediately
    if not q_art.questions:
        decisions = DecisionsArtifact(
            header=ArtifactHeader(
                artifact_id="REQ-DECISIONS",
                artifact_type="decisions",
                run_id=ctx.run.run_id,
                stage="stage1",
                producer="engine:kernel",
            ),
            decisions=[],
        )
        ctx.artifacts.write_yaml("spec", "decisions.yaml", decisions)
        ctx.upsert_step(clarify_step, stage_name, status="COMPLETED")
        return decisions

    # Auto mode: adopt recommended_option automatically; pause ONLY on blocker without recommended_option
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
                stage="stage1",
                producer="engine:kernel",
            ),
            decisions=entries,
        )
        ctx.artifacts.write_yaml("spec", "decisions.yaml", decisions)
        ctx.upsert_step(clarify_step, stage_name, status="COMPLETED")
        return decisions

    # Standard mode: pause for interactive user clarification
    ctx.pause_hitl(
        clarify_step,
        [ctx.artifacts.rel_path("spec", "questions.yaml")],
        "Clarification questions ready; awaiting user decisions.",
        extra={"kind": "clarify"},
    )
    raise RuntimeError("Unreachable")


async def run_stage1(ctx: StageContext) -> SpecBundleArtifact:
    """Execute Stage 1: ReqContext -> Clarify -> DraftPRD -> ApprovePRD -> GenTD -> VerifyTD -> ApproveTD -> PublishSpec."""
    ctx.run = ctx.store.update_run(ctx.run.run_id, current_stage="stage1")
    ctx.event_log.append("stage.started", payload={"stage": "stage1", "cycle": ctx.run.current_cycle})

    # If already published in this cycle, load and return
    spec_bundle_step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S1-PublishSpec")
    if spec_bundle_step and spec_bundle_step.status == "COMPLETED" and ctx.artifacts.abs_path("spec", "spec-bundle.yaml").is_file():
        return ctx.artifacts.read_yaml("spec", "spec-bundle.yaml", SpecBundleArtifact)

    # FR-S1-01 & FR-S1-02: ReqContext + Clarify
    decisions = await run_clarify_step(ctx, lite=False, stage_name="stage1")
    repo_context = ctx.artifacts.read_text("spec", "repo-context.md") if ctx.artifacts.abs_path("spec", "repo-context.md").is_file() else ""
    decisions_yaml = yaml.safe_dump(decisions.model_dump(mode="json"), sort_keys=False, allow_unicode=True)

    # FR-S1-03 & FR-S1-04: Draft PRD + Approve PRD
    prd_approve_step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S1-ApprovePRD")
    if not (prd_approve_step and prd_approve_step.status == "COMPLETED"):
        prd_path = ctx.artifacts.abs_path("spec", "prd.md")
        feedback = ctx.extra_state.pop("prd_reject_feedback", "")
        if not prd_path.is_file() or feedback:
            req_step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S1-ReqContext")
            prd_step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S1-PRD")
            sid = (prd_step.session_id if prd_step else None) or (req_step.session_id if req_step else None)
            await _draft_prd_with_validation(ctx, repo_context, decisions_yaml, sid, feedback)

        # Always validate current prd.md (including any user manual edits during PAUSED_HITL!)
        prd_md = ctx.artifacts.read_text("spec", "prd.md")
        val = validate_prd_markdown(prd_md)
        if not val.valid:
            if ctx.run.hitl_mode == "standard":
                ctx.pause_hitl(
                    "S1-ApprovePRD",
                    [ctx.artifacts.rel_path("spec", "prd.md")],
                    f"PRD validation errors (fix draft or reject to regenerate): {'; '.join(val.errors)}",
                    extra={"kind": "approve_prd", "validation_errors": val.errors},
                )
            else:
                ctx.escalate("S1-PRD", "ESCALATED_CHECK_FAILED", f"PRD validation failed: {'; '.join(val.errors)}")

        if ctx.run.hitl_mode == "standard" and not ctx.extra_state.pop("prd_approved", False):
            ctx.pause_hitl(
                "S1-ApprovePRD",
                [ctx.artifacts.rel_path("spec", "prd.md")],
                "PRD draft is ready for review and approval.",
                extra={"kind": "approve_prd"},
            )
        ctx.upsert_step("S1-ApprovePRD", "stage1", status="COMPLETED")

    prd_md = ctx.artifacts.read_text("spec", "prd.md")
    prd_val = validate_prd_markdown(prd_md)
    required_acs = [ac.id for ac in prd_val.acs if ac.required]
    optional_acs = [ac.id for ac in prd_val.acs if not ac.required]

    # FR-S1-05, FR-S1-06, FR-S1-07: Gen TD -> Verify TD -> Approve TD
    td_approve_step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S1-ApproveTD")
    if not (td_approve_step and td_approve_step.status == "COMPLETED"):
        td_path = ctx.artifacts.abs_path("spec", "td.md")
        td_feedback = ctx.extra_state.pop("td_reject_feedback", "")
        if not td_path.is_file() or td_feedback:
            await _gen_and_verify_td(ctx, prd_md, repo_context, required_acs, initial_feedback=td_feedback)

        td_md = ctx.artifacts.read_text("spec", "td.md")
        td_val = validate_td_markdown(td_md, required_acs=required_acs)
        if not td_val.valid:
            if ctx.run.hitl_mode == "standard":
                ctx.pause_hitl(
                    "S1-ApproveTD",
                    [ctx.artifacts.rel_path("spec", "td.md")],
                    f"TD validation errors: {'; '.join(td_val.errors)}",
                    extra={"kind": "approve_td", "validation_errors": td_val.errors},
                )
            else:
                ctx.escalate("S1-TD", "ESCALATED_CHECK_FAILED", f"TD validation failed: {'; '.join(td_val.errors)}")

        if ctx.run.hitl_mode == "standard" and not ctx.extra_state.pop("td_approved", False):
            ctx.pause_hitl(
                "S1-ApproveTD",
                [ctx.artifacts.rel_path("spec", "td.md"), ctx.artifacts.rel_path("spec", "td-verification.yaml")],
                "TD draft and verification report are ready for review and approval.",
                extra={"kind": "approve_td"},
            )
        ctx.upsert_step("S1-ApproveTD", "stage1", status="COMPLETED")

    # FR-S1-08: Publish SpecBundle (compute SHA-256 digests and freeze commit on integration)
    spec_files = [
        ctx.artifacts.rel_path("spec", fname)
        for fname in ("repo-context.md", "decisions.yaml", "prd.md", "td.md", "td-verification.yaml")
        if ctx.artifacts.abs_path("spec", fname).is_file()
    ]
    digests = ctx.artifacts.compute_digests(spec_files)

    bundle = SpecBundleArtifact(
        header=ArtifactHeader(
            artifact_id="REQ-SPEC-BUNDLE",
            artifact_type="spec_bundle",
            run_id=ctx.run.run_id,
            stage="stage1",
            version=ctx.run.current_cycle,
            status="frozen",
            producer="engine:kernel",
            derived_from=spec_files,
        ),
        source="stage1",
        ac_source="prd.md",
        requirement_summary=ctx.requirement_text[:500],
        required_acs=required_acs,
        optional_acs=optional_acs,
        files=digests,
    )
    ctx.artifacts.write_yaml("spec", "spec-bundle.yaml", bundle)

    commit_paths = spec_files + [ctx.artifacts.rel_path("spec", "spec-bundle.yaml")]
    if ctx.artifacts.abs_path("spec", "questions.yaml").is_file():
        commit_paths.append(ctx.artifacts.rel_path("spec", "questions.yaml"))

    sha = ctx.git.commit_all(
        ctx.integration_dir,
        subject=f"docs(af): freeze Stage 1 SpecBundle (cycle {ctx.run.current_cycle})",
        trailers={
            "AgentForge-Run": ctx.run.run_id,
            "AgentForge-Cycle": str(ctx.run.current_cycle),
            "AgentForge-Commit-Kind": "spec-freeze",
            "AgentForge-Stage": "stage1",
            "AgentForge-Step": "S1-PublishSpec",
        },
        paths=commit_paths,
    )
    ctx.upsert_step("S1-PublishSpec", "stage1", status="COMPLETED", commit_sha=sha)
    ctx.event_log.append("stage.completed", payload={"stage": "stage1", "commit_sha": sha})
    return bundle


async def _draft_prd_with_validation(
    ctx: StageContext,
    repo_context: str,
    decisions_yaml: str,
    session_id: str | None,
    feedback: str,
) -> None:
    adapter = ctx.get_agent("default")
    max_retries = ctx.config.guardrails.max_schema_self_heal
    current_fb = feedback
    sid = session_id

    for attempt in range(max_retries + 1):
        ctx.upsert_step("S1-PRD", "stage1", status="RUNNING", attempt=attempt + 1)
        res = await invoke_readonly_isolated(
            ctx=ctx,
            adapter=adapter,
            step_key="S1-PRD",
            stage="stage1",
            objective="Draft PRD Markdown with REQ-* and AC-* anchors",
            prompt=build_draft_prd_prompt(ctx.requirement_text, repo_context, decisions_yaml, feedback=current_fb),
            session_id_to_resume=sid,
        )
        sid = res.record.session_id or sid
        if res.record.exit_reason != ExitReason.SUCCEEDED:
            err = res.record.error_summary or "PRD drafting failed"
            _, tripped = ctx.record_step_error("S1-PRD", "stage1", err, category="prd_draft")
            if tripped or attempt >= max_retries:
                ctx.escalate("S1-PRD", "ESCALATED_OTHER", f"S1-PRD failed: {err}")
            current_fb = f"Previous attempt failed: {err}"
            continue

        val = validate_prd_markdown(res.text_output)
        if val.valid:
            ctx.artifacts.write_text("spec", "prd.md", res.text_output.strip() + "\n")
            ctx.upsert_step("S1-PRD", "stage1", status="COMPLETED", session_id=sid)
            return

        err_msg = "; ".join(val.errors)
        _, tripped = ctx.record_step_error("S1-PRD", "stage1", err_msg, category="prd_anchor")
        if tripped or attempt >= max_retries:
            ctx.escalate("S1-PRD", "ESCALATED_CHECK_FAILED", f"PRD anchor validation failed: {err_msg}")
        current_fb = f"PRD failed validation: {err_msg}. Fix all missing REQ-* / AC-* anchors."


async def _gen_and_verify_td(
    ctx: StageContext,
    prd_md: str,
    repo_context: str,
    required_acs: list[str],
    initial_feedback: str = "",
) -> None:
    writer_adapter = ctx.get_agent("default")
    reviewer_adapter = ctx.get_agent("review")
    max_revs = ctx.config.guardrails.max_td_verify_revisions
    td_step = ctx.store.get_step(ctx.run.run_id, ctx.run.current_cycle, "S1-TD")
    td_sid = td_step.session_id if td_step else None
    feedback = initial_feedback

    for rev in range(max_revs + 1):
        # 1. Generate / revise TD (S1-TD, reusing session on revisions)
        ctx.upsert_step("S1-TD", "stage1", status="RUNNING", attempt=rev + 1)
        gen_res = await invoke_readonly_isolated(
            ctx=ctx,
            adapter=writer_adapter,
            step_key="S1-TD",
            stage="stage1",
            objective="Generate Technical Design Markdown",
            prompt=build_gen_td_prompt(prd_md, repo_context, feedback=feedback),
            session_id_to_resume=td_sid,
        )
        td_sid = gen_res.record.session_id or td_sid
        if gen_res.record.exit_reason != ExitReason.SUCCEEDED:
            err = gen_res.record.error_summary or "TD generation failed"
            ctx.escalate("S1-TD", "ESCALATED_OTHER", f"S1-TD failed: {err}")

        td_md = gen_res.text_output.strip() + "\n"
        ctx.artifacts.write_text("spec", "td.md", td_md)

        # 2. Deterministic TD checks (headings + required AC references)
        det_val = validate_td_markdown(td_md, required_acs=required_acs)

        # 3. Independent read-only S1-TD-Verify[k] session (ALWAYS fresh session!)
        verify_key = f"S1-TD-Verify:{rev + 1}"
        verify_payload, verify_res = await invoke_structured_with_self_heal(
            ctx=ctx,
            adapter=reviewer_adapter,
            step_key=verify_key,
            stage="stage1",
            objective="Verify TD against repository and PRD",
            prompt=build_verify_td_prompt(prd_md, td_md, required_acs),
            payload_model=TDVerificationPayload,
            session_id=None,  # Rule 2: write and verify MUST use separate sessions
        )

        # Deterministic check on missing paths reported or AC gaps
        missing_paths = [
            p for p in verify_payload.missing_paths if not (ctx.integration_dir / p).exists()
        ]
        uncovered = list(dict.fromkeys(verify_payload.uncovered_acs + [ac for ac in required_acs if ac not in td_md]))
        passed = verify_payload.passed and det_val.valid and not missing_paths and not uncovered

        ver_art = TDVerificationArtifact(
            header=ArtifactHeader(
                artifact_id=f"VER-TD-{rev + 1}",
                artifact_type="td_verification",
                run_id=ctx.run.run_id,
                stage="stage1",
                version=rev + 1,
                status="frozen" if passed else "draft",
                producer=f"agent:{reviewer_adapter.cli_name}:{verify_key}",
            ),
            passed=passed,
            summary=verify_payload.summary,
            checked_paths=verify_payload.checked_paths,
            missing_paths=missing_paths,
            uncovered_acs=uncovered,
            issues=verify_payload.issues,
        )
        ctx.artifacts.write_yaml("spec", "td-verification.yaml", ver_art)
        ctx.upsert_step(verify_key, "stage1", status="COMPLETED" if passed else "FAILED")

        if passed:
            ctx.upsert_step("S1-TD", "stage1", status="COMPLETED", session_id=td_sid)
            return

        issue_lines = list(det_val.errors)
        if missing_paths:
            issue_lines.append(f"Missing paths: {', '.join(missing_paths)}")
        if uncovered:
            issue_lines.append(f"Uncovered ACs: {', '.join(uncovered)}")
        for iss in verify_payload.issues:
            issue_lines.append(f"[{iss.severity}/{iss.category}] {iss.description} ({iss.suggestion})")
        feedback = "\n".join(issue_lines) or verify_payload.summary

        _, tripped = ctx.record_step_error("S1-TD", "stage1", feedback, category="td_verify")
        if tripped or rev >= max_revs:
            ctx.escalate(
                "S1-TD",
                "ESCALATED_CHECK_FAILED",
                f"TD verification failed after {rev + 1} round(s): {feedback[:600]}",
            )
