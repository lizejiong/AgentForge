"""Pause-reason-routed crash-window & manual-rescue idempotent reconciler (TD §6.3)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml

from agentforge.contracts.base import sha256_file
from agentforge.contracts.impl import ChangeBundleArtifact
from agentforge.contracts.spec import SpecBundleArtifact
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.lock import find_processes_using_dir
from agentforge.kernel.store import EventLog, RunRecord, StateStore, StepStateRecord, utc_now_iso


@dataclass
class ReconcileReport:
    action: Literal[
        "proceed",
        "await_hitl_approval",
        "pause_uncommitted_manual_edits",
        "pause_upstream_tampered",
        "pause_history_mismatch",
        "reverify_manual_rescue",
        "reverify_conflict_resolved",
    ]
    message: str = ""
    reconciled_steps: list[str] = field(default_factory=list)
    rerun_steps: list[str] = field(default_factory=list)
    reverify_step_key: str | None = None
    manual_commits: list[str] = field(default_factory=list)
    tampered_files: list[str] = field(default_factory=list)
    conflict_task_id: str | None = None


class Reconciler:
    """Idempotent reconciler strictly routing by pause_reason before touching any git state.

    Core invariants (TD §6.3):
    1. Never blanket `git reset --hard && git clean -fd` on integration or manual rescue worktrees.
    2. Preserve HITL approval drafts across arbitrary interrupts and repeated `resume` calls.
    3. Protect uncommitted manual edits in integration or `ESCALATED_CONFLICT` task worktrees.
    4. Mark manual rescue commits as `PENDING_REVERIFY` (never `COMPLETED`), reset local counters,
       preserve `cross_stage_rollbacks`, and force re-running the originally failed check.
    5. Only clean up targeted incomplete merges where `status == 'MERGING'` and `pending_merge_id` is set.
    6. Reconcile crash-window commits strictly by `run_id + pending_merge_id`.
    """

    def __init__(
        self,
        store: StateStore,
        git: GitManager,
        event_log: EventLog | None = None,
    ) -> None:
        self.store = store
        self.git = git
        self.event_log = event_log

    def _emit(self, event_type: str, payload: dict, step_key: str | None = None) -> None:
        if self.event_log is not None:
            self.event_log.append(event_type, payload=payload, step_key=step_key)

    def verify_frozen_manifests(self, run: RunRecord, integration_dir: Path) -> list[str]:
        """Step 1: Verify SHA-256 hashes of frozen upstream manifests (spec-bundle / change-bundle)."""
        run_art_dir = integration_dir / ".agentforge" / "runs" / run.run_slug
        tampered: list[str] = []

        # Only check spec-bundle once past stage1
        spec_bundle_path = run_art_dir / "spec" / "spec-bundle.yaml"
        if run.current_stage in ("stage2", "stage3") and spec_bundle_path.is_file():
            raw = yaml.safe_load(spec_bundle_path.read_text(encoding="utf-8"))
            bundle = SpecBundleArtifact.model_validate(raw)
            if bundle.header.status == "frozen":
                for fdigest in bundle.files:
                    fp = integration_dir / fdigest.path
                    if not fp.is_file() or sha256_file(fp) != fdigest.sha256:
                        tampered.append(fdigest.path)

        # Only check change-bundle once in stage3
        change_bundle_path = run_art_dir / "impl" / "change-bundle.yaml"
        if run.current_stage == "stage3" and change_bundle_path.is_file():
            raw = yaml.safe_load(change_bundle_path.read_text(encoding="utf-8"))
            cbundle = ChangeBundleArtifact.model_validate(raw)
            if cbundle.header.status == "frozen":
                for fdigest in cbundle.files:
                    fp = integration_dir / fdigest.path
                    if not fp.is_file() or sha256_file(fp) != fdigest.sha256:
                        if fdigest.path.startswith(".agentforge/runs/") or not cbundle.external_manifest_digest:
                            tampered.append(fdigest.path)
                        # Versioned external inputs are revalidated by the Stage 3 external gate.
        return tampered

    def reconcile(self, run: RunRecord) -> ReconcileReport:
        integration_dir = self.git.integration_dir(run.run_slug)
        if not integration_dir.exists():
            self.git.create_integration_worktree(run.run_slug, run.base_commit_sha)

        # 1. Verify frozen upstream SHA-256 manifests
        tampered = self.verify_frozen_manifests(run, integration_dir)
        if tampered:
            msg = (
                f"Frozen upstream artifacts were modified: {', '.join(tampered)}. "
                "Please restore these files or explicitly re-run from the corresponding stage."
            )
            self._emit("reconcile.upstream_tampered", {"files": tampered})
            return ReconcileReport(
                action="pause_upstream_tampered",
                message=msg,
                tampered_files=tampered,
            )

        # 2. Route by pause_reason FIRST to protect HITL drafts & manual rescue work
        if run.status == "PAUSED_HITL" or run.pause_reason == "HITL_APPROVAL":
            # Strictly preserve draft files in integration worktree without reset/clean!
            self._emit(
                "reconcile.hitl_preserved",
                {"current_step": run.current_step, "draft_paths": run.pause_context.get("draft_paths", [])},
            )
            return ReconcileReport(
                action="await_hitl_approval",
                message="Preserved pending HITL approval drafts; awaiting user review/approval.",
            )

        if run.status == "ESCALATED":
            escalated_report = self._reconcile_escalated(run, integration_dir)
            if escalated_report is not None:
                return escalated_report

        # 3 & 4. Reconcile MERGING & RUNNING steps + verify COMPLETED commit ancestry
        steps = self.store.list_steps(run.run_id, cycle=run.current_cycle)

        # 3a. Verify all COMPLETED steps with commit_sha are ancestors of integration HEAD
        for step in steps:
            if step.status == "COMPLETED" and step.commit_sha:
                if not self.git.is_ancestor(step.commit_sha, "HEAD", integration_dir):
                    msg = (
                        f"History mismatch: completed step {step.step_key} commit "
                        f"{step.commit_sha[:8]} is missing from integration branch {run.integration_branch}. "
                        "Manual confirmation required before continuing."
                    )
                    self.store.update_run(
                        run.run_id,
                        status="ESCALATED",
                        pause_reason="ESCALATED_OTHER",
                        pause_context={"error": msg},
                        paused_head_sha=self.git.get_head_sha(integration_dir),
                    )
                    self._emit("reconcile.history_mismatch", {"step_key": step.step_key, "commit_sha": step.commit_sha})
                    return ReconcileReport(action="pause_history_mismatch", message=msg)

        reconciled: list[str] = []
        rerun: list[str] = []

        # 3b & 4a. Reconcile MERGING steps by exact (run_id, pending_merge_id)
        for step in steps:
            if step.status != "MERGING":
                continue
            if step.pending_merge_id:
                found = self.git.find_commit_by_merge_id(
                    integration_dir=integration_dir,
                    base_commit_sha=run.base_commit_sha,
                    run_id=run.run_id,
                    merge_id=step.pending_merge_id,
                )
                if found is not None:
                    # Crash happened AFTER git commit and BEFORE SQLite UPDATE!
                    # Idempotently finalize SQLite to COMPLETED without re-running agent or re-merging.
                    updated = step.model_copy(
                        update={
                            "status": "COMPLETED",
                            "commit_sha": found.sha,
                            "pending_merge_id": None,
                            "updated_at": utc_now_iso(),
                        }
                    )
                    self.store.upsert_step(updated)
                    self._cleanup_task_worktree_if_safe(run.run_slug, step.step_key)
                    reconciled.append(step.step_key)
                    self._emit(
                        "reconcile.merge_recovered",
                        {"step_key": step.step_key, "commit_sha": found.sha, "merge_id": step.pending_merge_id},
                        step_key=step.step_key,
                    )
                else:
                    # Merge did not commit: perform targeted cleanup of ONLY the incomplete merge
                    self.git.cleanup_incomplete_merge(integration_dir)
                    # Clean partial task worktree if not occupied and mark PENDING for clean retry
                    self._cleanup_task_worktree_if_safe(run.run_slug, step.step_key)
                    updated = step.model_copy(
                        update={
                            "status": "PENDING",
                            "pending_merge_id": None,
                            "updated_at": utc_now_iso(),
                        }
                    )
                    self.store.upsert_step(updated)
                    rerun.append(step.step_key)
                    self._emit(
                        "reconcile.incomplete_merge_cleaned",
                        {"step_key": step.step_key, "merge_id": step.pending_merge_id},
                        step_key=step.step_key,
                    )

        # 4b. Reconcile RUNNING steps
        for step in steps:
            if step.status != "RUNNING":
                continue
            if self._is_write_task_step(step.step_key):
                self._cleanup_task_worktree_if_safe(run.run_slug, step.step_key)
            updated = step.model_copy(
                update={
                    "status": "PENDING",
                    "pending_merge_id": None,
                    "updated_at": utc_now_iso(),
                }
            )
            self.store.upsert_step(updated)
            rerun.append(step.step_key)
            self._emit("reconcile.running_step_reset", {"step_key": step.step_key}, step_key=step.step_key)

        return ReconcileReport(
            action="proceed",
            message="Reconciliation complete.",
            reconciled_steps=reconciled,
            rerun_steps=rerun,
        )

    def _reconcile_escalated(self, run: RunRecord, integration_dir: Path) -> ReconcileReport | None:
        """Handle ESCALATED pauses: protect uncommitted edits, conflict worktrees, and manual rescue commits."""
        # Case A: Task-side conflict escalation (ESCALATED_CONFLICT)
        if run.pause_reason == "ESCALATED_CONFLICT":
            task_id = run.pause_context.get("task_id")
            step_key = run.pause_context.get("step_key") or (f"S2-Task:{task_id}" if task_id else run.current_step)
            if task_id:
                task_wt = self.git.task_worktree_dir(run.run_slug, task_id)
                if task_wt.exists():
                    # Protect uncommitted manual edits inside task worktree!
                    if not self.git.is_clean(task_wt):
                        msg = (
                            f"Uncommitted manual edits detected in conflict worktree for {task_id} ({task_wt}). "
                            "Worktree preserved. Please commit your conflict resolution or revert before running `resume`."
                        )
                        self._emit("reconcile.uncommitted_preserved", {"task_id": task_id, "scope": "task_worktree"})
                        return ReconcileReport(
                            action="pause_uncommitted_manual_edits",
                            message=msg,
                            conflict_task_id=task_id,
                        )
                    # Check if user resolved conflict (clean worktree + integration HEAD is ancestor of task HEAD)
                    integ_head = self.git.get_head_sha(integration_dir)
                    if self.git.is_ancestor(integ_head, "HEAD", task_wt):
                        self._mark_step_pending_reverify(run, step_key)
                        self._emit(
                            "reconcile.conflict_resolved_pending_reverify",
                            {"task_id": task_id, "step_key": step_key},
                            step_key=step_key,
                        )
                        return ReconcileReport(
                            action="reverify_conflict_resolved",
                            message=f"Conflict resolution committed in {task_id}; marked PENDING_REVERIFY to re-run task self-check before merge.",
                            reverify_step_key=step_key,
                            conflict_task_id=task_id,
                        )

        # Case B: Protect uncommitted manual edits on integration worktree
        if not self.git.is_clean(integration_dir):
            msg = (
                f"Uncommitted manual edits detected in integration worktree ({run.integration_branch}). "
                "Edits preserved. Please commit or revert your changes before running `resume`."
            )
            self._emit("reconcile.uncommitted_preserved", {"scope": "integration"})
            return ReconcileReport(
                action="pause_uncommitted_manual_edits",
                message=msg,
            )

        # Case C: Detect manual rescue commit(s) on integration relative to paused_head_sha
        if run.paused_head_sha:
            current_head = self.git.get_head_sha(integration_dir)
            if current_head != run.paused_head_sha and self.git.is_ancestor(run.paused_head_sha, current_head, integration_dir):
                new_commits = self.git.list_commits(f"{run.paused_head_sha}..{current_head}", integration_dir)
                manual_commits = [c.sha for c in new_commits if not c.is_agentforge_commit]
                if manual_commits:
                    target_step = run.pause_context.get("failed_step_key") or run.current_step
                    self._mark_step_pending_reverify(run, target_step)
                    self._emit(
                        "reconcile.manual_rescue_pending_reverify",
                        {"step_key": target_step, "manual_commits": manual_commits},
                        step_key=target_step,
                    )
                    return ReconcileReport(
                        action="reverify_manual_rescue",
                        message=(
                            f"Manual rescue commit(s) detected ({', '.join(s[:8] for s in manual_commits)}). "
                            f"Step '{target_step}' marked PENDING_REVERIFY (local counters reset; cross_stage_rollbacks preserved); "
                            "re-running originally failed check before marking COMPLETED."
                        ),
                        reverify_step_key=target_step,
                        manual_commits=manual_commits,
                    )

        return None

    def _mark_step_pending_reverify(self, run: RunRecord, step_key: str) -> None:
        """Mark step PENDING_REVERIFY and reset local retry counters while keeping cross_stage_rollbacks intact."""
        existing = self.store.get_step(run.run_id, run.current_cycle, step_key)
        now = utc_now_iso()
        if existing is not None:
            updated = existing.model_copy(
                update={
                    "status": "PENDING_REVERIFY",
                    "attempt": 0,
                    "last_error_sig": None,
                    "same_error_count": 0,
                    "updated_at": now,
                }
            )
        else:
            updated = StepStateRecord(
                run_id=run.run_id,
                cycle=run.current_cycle,
                step_key=step_key,
                stage=run.current_stage,
                status="PENDING_REVERIFY",
                attempt=0,
                last_error_sig=None,
                same_error_count=0,
                updated_at=now,
            )
        self.store.upsert_step(updated)
        # Note: cross_stage_rollbacks on runs table is intentionally NOT reset!

    @staticmethod
    def _is_write_task_step(step_key: str) -> bool:
        return step_key.startswith(("S2-Task:", "S2-Rework", "S3-Fix", "S3-TestGen"))

    def _cleanup_task_worktree_if_safe(self, run_slug: str, step_key: str) -> None:
        if not step_key.startswith("S2-Task:"):
            return
        task_id = step_key.split(":", 1)[1]
        wt_dir = self.git.task_worktree_dir(run_slug, task_id)
        branch = self.git.task_branch_name(run_slug, task_id)
        if wt_dir.exists() and not find_processes_using_dir(wt_dir):
            self.git.remove_worktree(wt_dir, branch=branch, check_occupancy=True)
