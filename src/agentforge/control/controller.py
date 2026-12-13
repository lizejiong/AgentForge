"""Unified WorkflowController shared by CLI and FastAPI local Web UI (TD §2.1 & §8.2)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Callable

import yaml

from agentforge.adapters.agy import AgyAdapter
from agentforge.adapters.base import AgentAdapter, CapabilityMatrix
from agentforge.adapters.claude_code import ClaudeCodeAdapter
from agentforge.adapters.codex import CodexAdapter
from agentforge.adapters.runner import get_adapter
from agentforge.config.loader import build_role_resolver, load_config
from agentforge.config.roles import RoleResolutionError
from agentforge.config.schema import ALL_ROLES, READONLY_ROLES
from agentforge.config.skills import SkillLoadError
from agentforge.contracts.base import ArtifactHeader
from agentforge.contracts.impl import TaskDAGArtifact
from agentforge.contracts.spec import (
    DecisionEntry,
    DecisionsArtifact,
    QuestionsArtifact,
    SpecBundleArtifact,
    validate_prd_markdown,
)
from agentforge.contracts.verify import FindingsArtifact
from agentforge.control.models import (
    ArtifactContentResponse,
    ClarifySubmission,
    ControlResult,
    CostBreakdownDTO,
    CostSummaryDTO,
    DiffSnapshot,
    DoctorSnapshot,
    FrozenRunSpec,
    LockStatusDTO,
    RoleDiagnosticDTO,
    RunRequest,
    RunSnapshot,
)
from agentforge.control.resolver import WorkspaceResolver
from agentforge.engine.workflow import WorkflowEngine, planned_stages
from agentforge.kernel.artifacts import ArtifactManager
from agentforge.kernel.gates import check_report_validity, run_plan_gate
from agentforge.kernel.git_manager import GitError, GitManager, make_run_slug
from agentforge.kernel.lock import RunLock, RunLockBusyError, inspect_run_lock
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.store import (
    EventLog,
    RunRecord,
    SqliteStateStore,
    StateStore,
    new_id,
    utc_now_iso,
)
from agentforge.reviews.versions import ConfigurationSnapshot


def diagnose_roles(
    repo_root: Path | None,
    adapters: list[CapabilityMatrix],
    *,
    project_agent_override: dict[str, Any] | None = None,
) -> list[RoleDiagnosticDTO]:
    """Evaluate all 7 standard roles against adapter capabilities, skills, prompt files, and MCP rules."""
    caps_by_cli = {cap.cli_name: cap for cap in adapters}
    try:
        resolver = build_role_resolver(repo_root, project_agent_override=project_agent_override)
    except Exception as exc:
        return [
            RoleDiagnosticDTO(
                role_name=role,
                cli="claude-code",
                ready=False,
                errors=[f"配置校验失败：{exc}"],
            )
            for role in ALL_ROLES
        ]

    diagnostics: list[RoleDiagnosticDTO] = []
    for role_name in ALL_ROLES:
        errors: list[str] = []
        warnings: list[str] = []
        role_cfg = resolver.config.agent.roles.get(role_name)
        try:
            resolved = resolver.resolve(role_name, load_skills=False)
        except (RoleResolutionError, SkillLoadError, ValueError) as exc:
            diagnostics.append(
                RoleDiagnosticDTO(
                    role_name=role_name,
                    cli=(role_cfg.cli if role_cfg and role_cfg.cli else resolver.config.agent.defaults.cli),
                    ready=False,
                    errors=[str(exc)],
                )
            )
            continue

        # Validate configured skills individually so all missing/oversized skills surface cleanly
        defaults = resolver.config.agent.defaults
        raw_skill_names: list[str] = []
        for s in (
            [*defaults.skills, *(role_cfg.skills if role_cfg else [])]
            if (role_cfg is None or role_cfg.inherit_skills)
            else list(role_cfg.skills)
        ):
            if s not in raw_skill_names:
                raw_skill_names.append(s)
        if raw_skill_names:
            try:
                resolver.skill_loader.load_skills(raw_skill_names)
            except (SkillLoadError, ValueError) as exc:
                errors.append(str(exc))

        cap = caps_by_cli.get(resolved.cli)
        if cap is None or not cap.installed:
            errors.append(f"CLI '{resolved.cli}' 未安装")
        else:
            if not cap.authenticated:
                errors.append(f"CLI '{resolved.cli}' 未登录（{cap.auth_detail}）")
            if cap.sandbox_error:
                errors.append(cap.sandbox_error)
            if role_name in READONLY_ROLES and not cap.read_only_enforced:
                errors.append(f"只读岗位 '{role_name}' 要求 CLI '{resolved.cli}' 支持只读限权")
            if resolved.model is not None and not cap.model_selection:
                errors.append(f"CLI '{resolved.cli}' 不支持显式指定模型 '{resolved.model}'")
            if resolved.reasoning_effort is not None and not cap.reasoning_effort:
                errors.append(f"CLI '{resolved.cli}' 不支持推理深度 '{resolved.reasoning_effort}'")
            if resolved.mcps and not cap.mcp_scoping:
                errors.append(f"CLI '{resolved.cli}' 不支持按调用隔离挂载 MCP")

        for mcp in resolved.mcps:
            if role_name in READONLY_ROLES and mcp.config.access != "read_only":
                errors.append(f"只读岗位 '{role_name}' 禁止挂载可写 MCP '{mcp.name}'")
            for env_var in mcp.config.env_passthrough:
                if env_var not in os.environ:
                    warnings.append(f"MCP '{mcp.name}' 所需环境变量 {env_var} 当前未设置")

        diagnostics.append(
            RoleDiagnosticDTO(
                role_name=role_name,
                cli=resolved.cli,
                model=resolved.model,
                reasoning_effort=resolved.reasoning_effort,
                prompt=role_cfg.prompt if role_cfg else None,
                rules=list(resolved.rules),
                skills=raw_skill_names,
                mcps=[m.name for m in resolved.mcps],
                source=resolved.source,
                field_sources=dict(resolved.field_sources),
                ready=len(errors) == 0,
                warnings=warnings,
                errors=errors,
            )
        )
    return diagnostics


class ArtifactPathError(ValueError):
    """Raised on path traversal or editing frozen/non-draft artifacts."""


class WorkflowController:
    """Single control plane for both CLI and Web UI using purely logical IDs."""

    def __init__(
        self,
        repo_root: Path,
        store: StateStore | None = None,
        adapter_factory: Callable[[str], AgentAdapter] = get_adapter,
        surface: str = "cli",
        post_merge_commit_hook: Callable[[str, str], None] | None = None,
        on_run_finished: Callable[[str], None] | None = None,
    ) -> None:
        self.default_repo_root = repo_root.resolve()
        db_path = self.default_repo_root / ".agentforge" / "state" / "agentforge.db"
        self.store: StateStore = store or SqliteStateStore(db_path)
        self.resolver = WorkspaceResolver(self.store)
        self.default_project = self.resolver.register_workspace(self.default_repo_root)
        self.adapter_factory = adapter_factory
        self.surface = surface
        self.post_merge_commit_hook = post_merge_commit_hook
        self.on_run_finished = on_run_finished
        self._bg_tasks: dict[str, asyncio.Task[Any]] = {}

    def _engine_for_run(self, run: RunRecord) -> WorkflowEngine:
        repo_root = self.resolver.resolve_repo_root(run.project_id)
        return WorkflowEngine(
            repo_root=repo_root,
            store=self.store,
            adapter_factory=self.adapter_factory,
            surface=self.surface,
            post_merge_commit_hook=self.post_merge_commit_hook,
        )

    async def doctor(self, project_id: str | None = None) -> DoctorSnapshot:
        pid = project_id or self.default_project.project_id
        proj = self.store.get_project(pid)
        if proj is None:
            raise KeyError(f"Unknown project_id: {pid}")
        repo_root = Path(proj.local_root_path)
        git = GitManager(repo_root)
        git_ok = True
        orig_branch = None
        head_sha = None
        git_detail = "ok"
        try:
            orig_branch, head_sha = git.ensure_valid_non_empty_repo()
        except GitError as exc:
            git_ok = False
            git_detail = str(exc)

        adapters = list(
            await asyncio.gather(
                ClaudeCodeAdapter().detect_capabilities(),
                CodexAdapter().detect_capabilities(),
                AgyAdapter().detect_capabilities(),
            )
        )
        roles = diagnose_roles(repo_root, adapters)
        return DoctorSnapshot(
            project_id=proj.project_id,
            project_name=proj.name,
            git_ok=git_ok,
            git_detail=git_detail,
            orig_branch=orig_branch,
            head_sha=head_sha,
            adapters=adapters,
            roles=roles,
        )

    def create_run(self, req: RunRequest, *, frozen: FrozenRunSpec | None = None) -> RunRecord:
        """Create a RunRecord and initialize its isolated integration branch/worktree."""
        repo_root = self.resolver.resolve_repo_root(req.project_id)
        cfg = load_config(repo_root)
        git = GitManager(repo_root)
        orig_branch, head_sha = git.ensure_valid_non_empty_repo()

        if frozen:
            existing = self.store.get_run(frozen.run_id)
            if existing:
                return existing
            base_sha = frozen.base_commit_sha
            if git.get_ref_sha(f"{base_sha}^{{commit}}") != base_sha:
                raise GitError(f"Approved base commit {base_sha} is unavailable in {repo_root.name}.")
            branch_start_sha = frozen.branch_start_sha or base_sha
            if git.get_ref_sha(f"{branch_start_sha}^{{commit}}") != branch_start_sha:
                raise GitError(
                    f"Target commit {branch_start_sha} is unavailable in {repo_root.name}."
                )
            orig_branch = frozen.base_ref
            submitted_sha = frozen.submitted_commit_sha
        elif req.entry_mode == "verify":
            if req.base_ref:
                base_sha = git.get_ref_sha(req.base_ref)
                if not base_sha:
                    raise GitError(f"Cannot resolve --base ref '{req.base_ref}'")
            else:
                base_sha = git.detect_default_base_ref("HEAD")
            branch_start_sha = head_sha
            submitted_sha = head_sha
        else:
            base_sha = head_sha
            branch_start_sha = head_sha
            submitted_sha = None

        hint = req.slug_hint or req.requirement_text[:40] or req.entry_mode
        run_id = frozen.run_id if frozen else new_id("run")
        run_slug = f"requirement-{run_id.removeprefix('run_')}" if frozen else make_run_slug(hint)
        hitl_mode = req.hitl_mode or cfg.guardrails.hitl_mode
        integ_branch, integration_dir = git.create_integration_worktree(
            run_slug,
            branch_start_sha,
            bootstrap=cfg.project.worktree_bootstrap,
        )

        now = utc_now_iso()
        entry_mode = frozen.entry_mode if frozen else req.entry_mode
        start_stage = "stage3" if entry_mode == "verify" else "stage2"
        run = RunRecord(
            run_id=run_id,
            project_id=req.project_id,
            run_slug=run_slug,
            entry_mode=entry_mode,
            hitl_mode=hitl_mode,
            status="INIT",
            current_cycle=1,
            current_stage=start_stage,
            current_step="init",
            orig_branch=orig_branch,
            base_commit_sha=base_sha,
            integration_branch=integ_branch,
            submitted_commit_sha=submitted_sha,
            created_at=now,
            updated_at=now,
        )
        engine = self._engine_for_run(run)
        if frozen and frozen.entry_mode == "requirement":
            self._write_frozen_run_spec(run, frozen, git, integration_dir, req.requirement_text)
        engine.save_run_meta(
            run_slug,
            {
                "requirement_text": req.requirement_text,
                "manual_spec_text": req.manual_spec_text,
                "skip_plan_approval": req.skip_plan_approval,
                "include_stage3": req.include_stage3,
                **({"requirement_id": frozen.requirement_id} if frozen else {}),
                **({"reference_paths": frozen.reference_paths} if frozen else {}),
                **({"image_paths": frozen.image_paths} if frozen and frozen.image_paths else {}),
                **(
                    {"project_agent_override": frozen.project_agent_override}
                    if frozen and frozen.project_agent_override
                    else {}
                ),
            },
        )
        self.store.create_run(run)
        event_log = EventLog(engine.event_log_path(run_slug), run_id=run_id)
        event_log.append(
            "run.created",
            payload={
                "entry_mode": entry_mode,
                "hitl_mode": hitl_mode,
                "base_commit_sha": base_sha,
                "integration_branch": integ_branch,
            },
        )
        return run

    @staticmethod
    def _write_frozen_run_spec(
        run: RunRecord, frozen: FrozenRunSpec, git: GitManager, integration_dir: Path, title: str
    ) -> None:
        validation = validate_prd_markdown(frozen.prd)
        if not validation.valid:
            raise ValueError("Invalid repository specification: " + " / ".join(validation.errors))
        artifacts = ArtifactManager(integration_dir, run.run_slug)
        names = ("prd.md", "context.md", "requirement.json")
        paths = [artifacts.rel_path("spec", name) for name in names]
        for name, content in zip(names, (frozen.prd, frozen.context, frozen.provenance), strict=True):
            artifacts.write_text("spec", name, content)
        bundle = SpecBundleArtifact(
            header=ArtifactHeader(
                artifact_id="REQ-SPEC-REPOSITORY",
                artifact_type="spec_bundle",
                run_id=run.run_id,
                stage="stage2",
                version=frozen.version,
                status="frozen",
                producer="engine:requirement",
                derived_from=paths,
            ),
            source="requirement",
            ac_source="prd.md",
            requirement_summary=title,
            required_acs=frozen.required_acs,
            optional_acs=frozen.optional_acs,
            files=artifacts.compute_digests(paths),
        )
        artifacts.write_yaml("spec", "spec-bundle.yaml", bundle)
        git.commit_all(
            integration_dir,
            subject="docs(af): freeze approved repository specification",
            trailers={"AgentForge-Run": run.run_id, "AgentForge-Requirement": frozen.requirement_id},
            paths=[*paths, artifacts.rel_path("spec", "spec-bundle.yaml")],
        )

    async def execute_run(
        self,
        run_id: str,
        extra_state: dict[str, Any] | None = None,
        proceed_from_hitl: bool = False,
    ) -> RunRecord:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        engine = self._engine_for_run(run)
        return await engine.execute_run(
            run_id,
            extra_state=extra_state,
            proceed_from_hitl=proceed_from_hitl,
        )

    def launch_background(
        self,
        run_id: str,
        extra_state: dict[str, Any] | None = None,
        proceed_from_hitl: bool = False,
    ) -> None:
        """Launch run execution as an async background task (used by FastAPI endpoints)."""
        existing = self._bg_tasks.get(run_id)
        if existing and not existing.done():
            return

        async def _runner() -> None:
            try:
                await self.execute_run(
                    run_id,
                    extra_state=extra_state,
                    proceed_from_hitl=proceed_from_hitl,
                )
            except RunLockBusyError:
                pass
            except Exception as exc:
                run = self.store.get_run(run_id)
                if run and run.status == "RUNNING":
                    self.store.update_run(
                        run_id,
                        status="FAILED",
                        pause_context={"error": str(exc)},
                    )
            finally:
                if self.on_run_finished:
                    self.on_run_finished(run_id)

        self._bg_tasks[run_id] = asyncio.create_task(_runner())

    def list_runs(self, project_id: str | None = None) -> list[RunSnapshot]:
        runs = self.store.list_runs(project_id=project_id)
        return [self.get_status(r.run_id) for r in runs]

    def get_status(self, run_id: str) -> RunSnapshot:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        engine = self._engine_for_run(run)
        meta = engine.load_run_meta(run.run_slug)
        requirement = meta.get("requirement_text")
        title = ""
        if isinstance(requirement, str) and requirement.strip():
            title = redact_text(requirement).strip().partition("\n")[0].partition("。")[0].strip()
            if len(title) > 72:
                title = f"{title[:72].rstrip()}…"
        project = self.store.get_project(run.project_id)
        lock_insp = inspect_run_lock(engine.run_lock_file(run.run_slug), self.store, run_id)
        steps = self.store.list_steps(run_id)
        invs = self.store.list_invocations(run_id)

        by_role: dict[str, CostBreakdownDTO] = {}
        by_model: dict[str, CostBreakdownDTO] = {}
        for inv in invs:
            dur = int(inv.get("duration_ms") or 0)
            in_tok = int(inv.get("input_tokens") or 0)
            out_tok = int(inv.get("output_tokens") or 0)
            c_usd = float(inv.get("cost_usd") or 0.0)

            role_key = str(inv.get("role_name") or "coder")
            r_entry = by_role.setdefault(role_key, CostBreakdownDTO())
            r_entry.duration_ms += dur
            r_entry.input_tokens += in_tok
            r_entry.output_tokens += out_tok
            r_entry.cost_usd = round(r_entry.cost_usd + c_usd, 6)
            r_entry.invocation_count += 1

            model_key = f"{inv.get('cli_name', 'unknown')}:{inv.get('model') or 'default'}"
            m_entry = by_model.setdefault(model_key, CostBreakdownDTO())
            m_entry.duration_ms += dur
            m_entry.input_tokens += in_tok
            m_entry.output_tokens += out_tok
            m_entry.cost_usd = round(m_entry.cost_usd + c_usd, 6)
            m_entry.invocation_count += 1

        cost = CostSummaryDTO(
            total_duration_ms=sum(int(i.get("duration_ms") or 0) for i in invs),
            total_input_tokens=sum(int(i.get("input_tokens") or 0) for i in invs),
            total_output_tokens=sum(int(i.get("output_tokens") or 0) for i in invs),
            total_cost_usd=round(sum(float(i.get("cost_usd") or 0.0) for i in invs), 6),
            invocation_count=len(invs),
            by_role=by_role,
            by_model=by_model,
        )

        # Report validity double-check (TD §7.3)
        report_valid: bool | None = None
        report_detail: str | None = None
        integ_dir = engine.git.integration_dir(run.run_slug)
        if run.verified_commit_sha and integ_dir.exists():
            report_valid, report_detail = check_report_validity(
                engine.git, integ_dir, run.run_slug, run.verified_commit_sha
            )

        # List existing artifact relative paths (inside .agentforge/runs/<run-slug>/)
        art_files: list[str] = []
        run_art_root = integ_dir / ".agentforge" / "runs" / run.run_slug
        if run_art_root.is_dir():
            for p in sorted(run_art_root.rglob("*")):
                if p.is_file():
                    art_files.append(p.relative_to(run_art_root).as_posix())

        configuration_versions = {}
        configuration_path = engine.review_snapshot_path(run.run_slug)
        if configuration_path.is_file():
            configuration = ConfigurationSnapshot.model_validate_json(configuration_path.read_bytes())
            configuration_versions = {target: entry.revision for target, entry in configuration.values.items() if entry.revision}
        return RunSnapshot(
            run_id=run.run_id,
            project_id=run.project_id,
            run_slug=run.run_slug,
            title=title or run.run_slug,
            project_name=project.name if project else "",
            planned_stages=planned_stages(run.entry_mode, bool(meta.get("include_stage3", True))),
            entry_mode=run.entry_mode,
            hitl_mode=run.hitl_mode,
            status=run.status,
            pause_reason=run.pause_reason,
            pause_context=run.pause_context,
            current_cycle=run.current_cycle,
            current_stage=run.current_stage,
            current_step=run.current_step,
            orig_branch=run.orig_branch,
            base_commit_sha=run.base_commit_sha,
            integration_branch=run.integration_branch,
            submitted_commit_sha=run.submitted_commit_sha,
            verified_commit_sha=run.verified_commit_sha,
            cross_stage_rollbacks=run.cross_stage_rollbacks,
            cancel_requested_at=run.cancel_requested_at,
            created_at=run.created_at,
            updated_at=run.updated_at,
            lock=LockStatusDTO(
                locked=lock_insp.locked,
                owner_pid=lock_insp.owner_pid,
                possibly_stuck=lock_insp.possibly_stuck,
                heartbeat_age_sec=lock_insp.heartbeat_age_sec,
            ),
            steps=steps,
            invocations=invs,
            cost=cost,
            report_valid=report_valid,
            report_validity_detail=report_detail,
            artifacts_list=art_files,
            configuration_versions=configuration_versions,
            requirement_id=meta.get("requirement_id"),
        )

    # -- Artifacts Read / Safe Draft Edit (TD §8.1) --
    def _resolve_artifact_path(self, run: RunRecord, rel_path: str) -> tuple[Path, Path, str]:
        engine = self._engine_for_run(run)
        integ_dir = engine.git.integration_dir(run.run_slug)
        base_dir = (integ_dir / ".agentforge" / "runs" / run.run_slug).resolve()

        # Normalize either "spec/prd.md" or ".agentforge/runs/<slug>/spec/prd.md"
        prefix = f".agentforge/runs/{run.run_slug}/"
        clean_rel = rel_path[len(prefix) :] if rel_path.startswith(prefix) else rel_path.lstrip("/")
        candidate = (base_dir / clean_rel).resolve()
        try:
            candidate.relative_to(base_dir)
        except ValueError as exc:
            raise ArtifactPathError(f"Path traversal rejected: '{rel_path}'") from exc
        return base_dir, candidate, clean_rel

    def _is_editable_draft(self, run: RunRecord, clean_rel: str) -> bool:
        if run.status != "PAUSED_HITL":
            return False
        drafts = run.pause_context.get("draft_paths") or []
        prefix = f".agentforge/runs/{run.run_slug}/"
        norm_drafts = {d[len(prefix) :] if d.startswith(prefix) else d for d in drafts}
        return clean_rel in norm_drafts

    def get_artifact(self, run_id: str, rel_path: str) -> ArtifactContentResponse:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        _, target, clean_rel = self._resolve_artifact_path(run, rel_path)
        if not target.is_file():
            raise FileNotFoundError(f"Artifact not found: {clean_rel}")
        return ArtifactContentResponse(
            run_id=run_id,
            rel_path=clean_rel,
            content=target.read_text(encoding="utf-8"),
            editable=self._is_editable_draft(run, clean_rel),
        )

    def put_artifact(self, run_id: str, rel_path: str, content: str) -> ArtifactContentResponse:
        """Edit a pending HITL draft artifact with path-traversal protection and immediate validation."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        _, target, clean_rel = self._resolve_artifact_path(run, rel_path)
        if not self._is_editable_draft(run, clean_rel):
            raise ArtifactPathError(
                f"Artifact '{clean_rel}' is not an editable draft in current status '{run.status}'."
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

        # Immediate validation according to artifact type
        val_errors = self._validate_draft(run, clean_rel, content)
        return ArtifactContentResponse(
            run_id=run_id,
            rel_path=clean_rel,
            content=content,
            editable=True,
            validation_errors=val_errors,
        )

    def _validate_draft(self, run: RunRecord, clean_rel: str, content: str) -> list[str]:
        engine = self._engine_for_run(run)
        integ_dir = engine.git.integration_dir(run.run_slug)
        artifacts = ArtifactManager(integ_dir, run.run_slug)

        if clean_rel == "impl/tasks.yaml":
            try:
                raw = yaml.safe_load(content)
                dag = TaskDAGArtifact.model_validate(raw)
            except Exception as exc:
                return [f"Schema error: {exc}"]
            req_acs = []
            require_tasks_acs = run.entry_mode in ("lite", "manual")
            if artifacts.abs_path("spec", "spec-bundle.yaml").is_file():
                sb = artifacts.read_yaml("spec", "spec-bundle.yaml", SpecBundleArtifact)
                req_acs = sb.required_acs
                require_tasks_acs = sb.ac_source == "tasks.yaml"
            return run_plan_gate(dag, required_acs=req_acs, require_tasks_acs=require_tasks_acs).errors
        return []

    _FEEDBACK_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}

    def _save_feedback_images(
        self, run: RunRecord, images: Sequence[tuple[str, bytes]]
    ) -> list[Path]:
        if not images:
            return []
        engine = self._engine_for_run(run)
        img_dir = engine.run_state_dir(run.run_slug) / "feedback_images"
        img_dir.mkdir(parents=True, exist_ok=True)
        meta = engine.load_run_meta(run.run_slug)
        existing: list[str] = [str(p) for p in meta.get("image_paths", [])]
        saved: list[Path] = []
        for idx, (name, data) in enumerate(images, start=1):
            ext = Path(name).suffix.lower()
            if ext not in self._FEEDBACK_IMAGE_EXTS:
                raise ValueError(f"审批附件仅支持 PNG/JPG/WebP 截图，不支持：{ext or name}")
            stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(name).stem).strip("_")[:32] or f"shot_{idx}"
            digest = hashlib.sha256(data).hexdigest()[:12]
            dest = (img_dir / f"{digest}_{stem}{ext}").resolve()
            if not dest.is_file():
                dest.write_bytes(data)
            saved.append(dest)
            dest_str = str(dest)
            if dest_str not in existing:
                existing.append(dest_str)
        meta["image_paths"] = existing
        engine.save_run_meta(run.run_slug, meta)
        return saved

    # -- HITL Actions: Clarify, Approve, Reject, Waive --
    def submit_clarify(
        self,
        run_id: str,
        submission: ClarifySubmission,
        images: Sequence[tuple[str, bytes]] = (),
    ) -> DecisionsArtifact:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        saved_images = self._save_feedback_images(run, images)
        engine = self._engine_for_run(run)
        integ_dir = engine.git.integration_dir(run.run_slug)
        artifacts = ArtifactManager(integ_dir, run.run_slug)

        q_map: dict[str, str] = {}
        if artifacts.abs_path("spec", "questions.yaml").is_file():
            q_art = artifacts.read_yaml("spec", "questions.yaml", QuestionsArtifact)
            q_map = {q.id: q.question for q in q_art.questions}

        img_note = (
            "\n附带参考截图：" + ", ".join(str(p) for p in saved_images)
            if saved_images
            else ""
        )
        entries = [
            DecisionEntry(
                question_id=a.question_id,
                question=q_map.get(a.question_id, a.question_id),
                selected_option=a.selected_option,
                rationale=(a.rationale + img_note).strip() if idx == 0 else a.rationale,
                auto_selected=False,
            )
            for idx, a in enumerate(submission.answers)
        ]
        decisions = DecisionsArtifact(
            header=ArtifactHeader(
                artifact_id="REQ-DECISIONS",
                artifact_type="decisions",
                run_id=run_id,
                stage="stage2",
                status="frozen",
                producer="user:hitl",
            ),
            decisions=entries,
        )
        artifacts.write_yaml("spec", "decisions.yaml", decisions)
        return decisions

    async def approve(self, run_id: str, background: bool = False) -> ControlResult:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        if run.status != "PAUSED_HITL":
            return ControlResult(ok=False, run_id=run_id, status=run.status, message="Run is not in PAUSED_HITL state.")

        kind = run.pause_context.get("kind", "")
        extra: dict[str, Any] = {}
        if kind == "approve_plan":
            extra["plan_approved"] = True
        elif kind == "confirm_diff_gate":
            extra["approved_diff_gate_head"] = (
                run.pause_context.get("head_sha") or run.paused_head_sha or ""
            )
        elif kind == "approve_final":
            extra["final_approved"] = True
            if run.pause_context.get("approved_report_sha"):
                extra["expected_report_sha"] = run.pause_context.get("approved_report_sha")
            if run.pause_context.get("verified_commit_sha"):
                extra["expected_verified_sha"] = run.pause_context.get("verified_commit_sha")
            if run.pause_context.get("acceptance_report_sha256"):
                extra["expected_acceptance_sha256"] = run.pause_context.get("acceptance_report_sha256")

        if background:
            self.launch_background(run_id, extra_state=extra, proceed_from_hitl=True)
            return ControlResult(ok=True, run_id=run_id, status="RUNNING", message="Approved; resuming pipeline.")

        updated = await self.execute_run(run_id, extra_state=extra, proceed_from_hitl=True)
        errs = updated.pause_context.get("validation_errors", []) if updated.status == "PAUSED_HITL" else []
        return ControlResult(
            ok=len(errs) == 0,
            run_id=run_id,
            status=updated.status,
            message=updated.pause_context.get("message", f"Run status: {updated.status}"),
            validation_errors=errs,
        )

    async def reject(
        self,
        run_id: str,
        feedback: str,
        background: bool = False,
        images: Sequence[tuple[str, bytes]] = (),
    ) -> ControlResult:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")

        is_stage3_escalated = (
            run.status == "ESCALATED" and run.current_stage == "stage3"
        )
        if run.status != "PAUSED_HITL" and not is_stage3_escalated:
            return ControlResult(
                ok=False,
                run_id=run_id,
                status=run.status,
                message="Run is not in PAUSED_HITL or Stage 3 ESCALATED state.",
            )

        kind = "approve_final" if is_stage3_escalated else run.pause_context.get("kind", "")
        if kind == "approve_final" and run.entry_mode == "verify":
            return ControlResult(
                ok=False,
                run_id=run_id,
                status=run.status,
                message="独立验收模式不包含实现阶段，无法打回修改。",
            )
        if kind not in ("approve_plan", "approve_final", "confirm_diff_gate"):
            return ControlResult(ok=False, run_id=run_id, status=run.status, message=f"Cannot reject gate '{kind}'.")

        saved_images = self._save_feedback_images(run, images)
        enriched = feedback.strip()
        if is_stage3_escalated:
            blocking = run.pause_context.get("blocking_reasons")
            audit_msg = str(run.pause_context.get("message") or "").strip()
            reason_lines: list[str] = []
            if isinstance(blocking, list) and blocking:
                reason_lines = [f"- {item}" for item in blocking if str(item).strip()]
            elif audit_msg:
                reason_lines = [f"- {audit_msg}"]
            base_block = (
                "Stage 3 验收未通过，请针对以下阻断/未通过项进行增量修复并补齐对应测试：\n"
                + "\n".join(reason_lines)
                if reason_lines
                else "Stage 3 验收未通过，请排查并修复未通过项后重新验收。"
            )
            if enriched:
                enriched = f"{base_block}\n\n人工补充意见：\n{enriched}"
            else:
                enriched = base_block
        if saved_images:
            img_block = "本轮审批新增参考截图（请直接查看图片按图调整）：\n" + "\n".join(
                f"- {p}" for p in saved_images
            )
            enriched = f"{enriched}\n\n{img_block}" if enriched else img_block

        extra: dict[str, Any] = {}
        if kind == "approve_plan":
            extra["plan_reject_feedback"] = enriched or "Please revise the Task DAG plan."
        elif kind == "confirm_diff_gate":
            gate_errs = run.pause_context.get("diff_gate_errors") or []
            err_block = "\n".join(f"- {e}" for e in gate_errs) if isinstance(gate_errs, list) else ""
            base = (
                f"人工拒绝放行测试防退化告警，请恢复被删除的原有测试并修正以下问题：\n{err_block}"
                if err_block
                else "人工拒绝放行测试防退化告警，请恢复原有测试并修正问题。"
            )
            extra["diff_gate_reject_feedback"] = f"{base}\n\n人工补充意见：\n{enriched}" if enriched else base
        elif kind == "approve_final":
            extra["final_reject_feedback"] = enriched or "请根据人工审批意见补充修改并重新验收。"

        if background:
            self.launch_background(run_id, extra_state=extra, proceed_from_hitl=True)
            return ControlResult(ok=True, run_id=run_id, status="RUNNING", message="Rejected with feedback; revising.")

        updated = await self.execute_run(run_id, extra_state=extra, proceed_from_hitl=True)
        return ControlResult(ok=True, run_id=run_id, status=updated.status, message=f"Run status: {updated.status}")

    async def resume(self, run_id: str, background: bool = False) -> ControlResult:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        engine = self._engine_for_run(run)
        # Pre-check lock non-destructively so background mode reports RunLockBusyError cleanly
        insp = inspect_run_lock(engine.run_lock_file(run.run_slug), self.store, run_id)
        if insp.locked:
            raise RunLockBusyError(run_id=run_id, owner_pid=insp.owner_pid, possibly_stuck=insp.possibly_stuck)

        if background:
            self.launch_background(run_id)
            return ControlResult(ok=True, run_id=run_id, status="RUNNING", message="Resuming run in background.")

        updated = await self.execute_run(run_id)
        return ControlResult(
            ok=True,
            run_id=run_id,
            status=updated.status,
            message=updated.pause_context.get("reconcile_message") or updated.pause_context.get("message") or updated.status,
        )

    async def reverify_run(self, run_id: str, background: bool = False) -> ControlResult:
        """Start a fresh Stage 3 verification cycle on the current integration branch HEAD (e.g. after manual fixes made a COMPLETED run STALE)."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        if run.status not in ("COMPLETED", "ESCALATED", "FAILED"):
            return ControlResult(
                ok=False,
                run_id=run_id,
                status=run.status,
                message=f"Run in status '{run.status}' cannot start a fresh verification cycle.",
            )
        if run.current_stage != "stage3" or not run.submitted_commit_sha:
            return ControlResult(
                ok=False,
                run_id=run_id,
                status=run.status,
                message="Only runs that have completed implementation and entered Stage 3 can be reverified.",
            )
        engine = self._engine_for_run(run)
        meta = engine.load_run_meta(run.run_slug)
        if "stage3" not in planned_stages(run.entry_mode, bool(meta.get("include_stage3", True))):
            return ControlResult(
                ok=False,
                run_id=run_id,
                status=run.status,
                message="This run does not include Stage 3 verification.",
            )
        insp = inspect_run_lock(engine.run_lock_file(run.run_slug), self.store, run_id)
        if insp.locked:
            raise RunLockBusyError(run_id=run_id, owner_pid=insp.owner_pid, possibly_stuck=insp.possibly_stuck)

        integ_dir = engine.git.integration_dir(run.run_slug)
        if not integ_dir.exists():
            return ControlResult(
                ok=False,
                run_id=run_id,
                status=run.status,
                message="Integration worktree does not exist; cannot reverify.",
            )
        if run.entry_mode != "verify":
            spec_bundle = integ_dir / ".agentforge" / "runs" / run.run_slug / "spec" / "spec-bundle.yaml"
            if not spec_bundle.is_file():
                return ControlResult(
                    ok=False,
                    run_id=run_id,
                    status=run.status,
                    message="Frozen specification bundle is missing; cannot reverify without Stage 1/2 artifacts.",
                )
        if not engine.git.is_clean(integ_dir):
            return ControlResult(
                ok=False,
                run_id=run_id,
                status=run.status,
                message="Integration worktree has uncommitted changes. Commit or revert them before reverifying.",
            )

        head_sha = engine.git.get_head_sha(integ_dir)
        new_cycle = run.current_cycle + 1
        self.store.update_run(
            run_id,
            status="INIT",
            current_cycle=new_cycle,
            current_stage="stage3",
            current_step="reverify",
            submitted_commit_sha=head_sha,
            verified_commit_sha=None,
            pause_reason=None,
            pause_context={},
        )
        event_log = EventLog(engine.event_log_path(run.run_slug), run_id=run_id)
        event_log.append(
            "run.reverify_started",
            payload={"cycle": new_cycle, "submitted_commit_sha": head_sha},
        )

        if background:
            self.launch_background(run_id)
            return ControlResult(
                ok=True,
                run_id=run_id,
                status="RUNNING",
                message=f"Starting Stage 3 verification cycle {new_cycle} on {head_sha[:8]}.",
            )

        updated = await self.execute_run(run_id)
        return ControlResult(
            ok=True,
            run_id=run_id,
            status=updated.status,
            message=updated.pause_context.get("message") or updated.status,
        )

    async def request_cancel(self, run_id: str) -> ControlResult:
        """Cooperative cancel (TD §6.2): NEVER grabs run.lock while live executor holds it!
        If the original executor is dead (non-blocking flock succeeds), safely verifies PIDs & dir occupancy.
        """
        run = self.store.request_cancel(run_id)
        engine = self._engine_for_run(run)
        event_log = EventLog(engine.event_log_path(run.run_slug), run_id=run_id)
        event_log.append("run.cancel_requested", payload={"run_id": run_id})

        lock = RunLock(
            lock_file=engine.run_lock_file(run.run_slug),
            store=self.store,
            run_id=run_id,
            surface=self.surface,
        )
        try:
            lock.acquire()
        except RunLockBusyError:
            # Original executor is alive and will observe cancel_requested_at within 0.5s!
            self.store.update_run(run_id, status="CANCELING")
            return ControlResult(
                ok=True,
                run_id=run_id,
                status="CANCELING",
                message="Cancellation requested; active executor is shutting down and confirming cleanup.",
            )

        # Original executor is not running: perform safe residual cleanup & confirmation ourselves
        try:
            updated = await engine._finalize_cancel(run, lock, event_log)
            return ControlResult(
                ok=True,
                run_id=run_id,
                status=updated.status,
                message=updated.pause_context.get("message", updated.status),
            )
        finally:
            lock.release(keep_record_if_residual=True)

    def get_diff(self, run_id: str, include_run_artifacts: bool = True) -> DiffSnapshot:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        engine = self._engine_for_run(run)
        integ_dir = engine.git.integration_dir(run.run_slug)
        head_sha = engine.git.get_head_sha(integ_dir)
        pathspecs = () if include_run_artifacts else (".", ":(exclude,top).agentforge/runs/**")
        files = engine.git.changed_files(run.base_commit_sha, head_sha, integ_dir, pathspecs=pathspecs)
        diff = engine.git.unified_diff(run.base_commit_sha, head_sha, integ_dir, pathspecs=pathspecs)
        return DiffSnapshot(
            run_id=run_id,
            base_commit_sha=run.base_commit_sha,
            head_sha=head_sha,
            changed_files=files,
            unified_diff=diff,
        )

    def waive_finding(self, run_id: str, finding_id: str, reason: str) -> ControlResult:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        if run.hitl_mode != "standard":
            return ControlResult(
                ok=False,
                run_id=run_id,
                status=run.status,
                message="Waiving findings is only permitted in standard HITL mode (not auto mode).",
            )
        engine = self._engine_for_run(run)
        integ_dir = engine.git.integration_dir(run.run_slug)
        artifacts = ArtifactManager(integ_dir, run.run_slug)
        if not artifacts.abs_path("verify", "findings.yaml").is_file():
            return ControlResult(ok=False, run_id=run_id, status=run.status, message="findings.yaml does not exist yet.")
        f_art = artifacts.read_yaml("verify", "findings.yaml", FindingsArtifact)
        target = next((f for f in f_art.findings if f.id == finding_id), None)
        if target is None:
            return ControlResult(ok=False, run_id=run_id, status=run.status, message=f"Finding '{finding_id}' not found.")
        if target.severity != "Major":
            return ControlResult(
                ok=False,
                run_id=run_id,
                status=run.status,
                message=f"Only Major findings can be waived; '{finding_id}' is {target.severity}.",
            )
        target.status = "waived"
        target.waiver_reason = reason
        artifacts.write_yaml("verify", "findings.yaml", f_art)
        artifacts.write_text("verify", "code-review-report.md", artifacts.render_code_review_md(f_art))
        EventLog(engine.event_log_path(run.run_slug), run_id=run_id).append(
            "finding.waived",
            payload={"finding_id": finding_id, "waiver_reason": reason},
        )
        return ControlResult(ok=True, run_id=run_id, status=run.status, message=f"Finding {finding_id} waived.")

    async def clean_worktrees(self, run_id: str | None = None) -> list[str]:
        """Re-check residual processes/occupancy and clean up safe temporary worktrees."""
        runs = [self.store.get_run(run_id)] if run_id else self.store.list_runs()
        cleaned: list[str] = []
        for r in runs:
            if r is None:
                continue
            if r.status == "CANCEL_PENDING_CLEANUP":
                res = await self.request_cancel(r.run_id)
                if res.status == "CANCELED":
                    cleaned.append(f"{r.run_slug}: cleaned and marked CANCELED")
            elif r.status in ("CANCELED", "COMPLETED", "FAILED"):
                engine = self._engine_for_run(r)
                wt_base = engine.git.worktrees_base(r.run_slug)
                if wt_base.is_dir():
                    for child in wt_base.iterdir():
                        if child.name == "integration":
                            continue
                        if engine.git.remove_worktree(child, check_occupancy=True):
                            cleaned.append(f"{r.run_slug}/{child.name}")
        return cleaned
