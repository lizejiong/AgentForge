"""TD generation, plan/TD saving, approval, and revision."""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

from agentforge.adapters.base import ExitReason, TaskDelegation
from agentforge.adapters.runner import InvocationRunner
from agentforge.config.loader import (
    build_role_resolver,
)
from agentforge.control.resolver import make_project_id
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.store import SqliteStateStore, new_id, utc_now_iso
from agentforge.prompts.analyst import (
    build_requirement_td_prompt,
)
from agentforge.requirements._builds import check_test_script, freeze_builds, project_commands
from agentforge.requirements._external_prod import supersede_production
from agentforge.requirements._external_sources import fetch_references, trusted_plan
from agentforge.requirements._managed_repos import ManagedRepo
from agentforge.requirements._publisher import enqueue_publications
from agentforge.requirements._verify_range import validate_range
from agentforge.requirements.models import (
    Candidate,
    CandidateRequest,
    DeliveryPlan,
    RequirementRecord,
    SourceDocument,
)
from agentforge.requirements.plan import (
    verify_plan,
)
from agentforge.requirements.prd import (
    render_enterprise_prd,
)
from agentforge.requirements.sources import image_filename, read_source
from agentforge.reviews.versions import SHARED, ReviewDatabase


class RequirementSpecLifecycleMixin:
    def save_plan(self, requirement_id: str, plan: DeliveryPlan) -> RequirementRecord:
        def save(record: RequirementRecord) -> None:
            self._require_draft(record)
            record.plan = trusted_plan(record, plan)

        return self.store.update(requirement_id, save)

    def save_td(self, requirement_id: str, td_markdown: str) -> RequirementRecord:
        def save(record: RequirementRecord) -> None:
            self._require_draft(record)
            record.td_markdown = td_markdown

        return self.store.update(requirement_id, save)

    async def generate_td(
        self,
        requirement_id: str,
        feedback: str = "",
        images: Sequence[tuple[str, bytes]] = (),
    ) -> RequirementRecord:
        """Stage 1 TD generation/revision right after PRD (read-only across planned repositories)."""
        record = self.store.get(requirement_id)
        self._require_draft(record)
        if record.plan is None:
            raise ValueError("Generate the PRD plan before creating the technical design (TD).")
        verify_plan(record, record.plan)

        pending_sources: list[tuple[SourceDocument, bytes]] = []
        added_image_names: list[str] = []
        if images:
            start_idx = len(record.sources) + 1
            for index, (name, data) in enumerate(images, start=start_idx):
                src = read_source(f"S{index}", name, data)
                if src.kind != "image":
                    raise ValueError("审阅意见附件仅支持 PNG/JPG/WebP 图片截图。")
                pending_sources.append((src, data))
                added_image_names.append(f"`sources/images/{image_filename(src)}`（{src.name}）")

        all_sources = [*record.sources, *(src for src, _ in pending_sources)]
        pending_bytes = {src.source_id: data for src, data in pending_sources}

        repositories = self._frozen_repositories(record)
        project_override = self._project_agent_override(record.project_id)
        analysis_repo_root = (
            repositories[record.candidates[0].repo_id].path
            if len(record.candidates) == 1
            else None
        )
        role_resolver = build_role_resolver(
            analysis_repo_root,
            project_agent_override=project_override,
            external_resources=self.store.get_project(record.project_id).external_resources,
        )
        review_db = ReviewDatabase()
        if analysis_repo_root is not None:
            analysis_scope = make_project_id(analysis_repo_root)
            review_db.migrate(role_resolver, analysis_scope)
        else:
            analysis_scope = SHARED
        frozen_analysis_config = review_db.snapshot(role_resolver, analysis_scope)
        role_resolver = frozen_analysis_config.apply(role_resolver)
        resolved_role = role_resolver.resolve_for_step(
            "planner", entry_mode=record.entry_mode, step_key="R-TD", mode="read_only"
        )
        external_context, _ = await fetch_references(record, resolved_role)
        adapter = self.workflow.adapter_factory(resolved_role.cli)

        plan_store = SqliteStateStore(self.store.db_path)
        event_log = self._event_log(requirement_id)
        is_revision = bool((feedback.strip() or added_image_names) and record.td_markdown.strip())
        event_log.append(
            "requirement.td_started",
            step_key="R-TD",
            payload={
                "stage": "stage1",
                "message": (
                    f"根据审阅意见修订技术设计 (TD){f'（附 {len(added_image_names)} 张新截图）' if added_image_names else ''}"
                    if is_revision
                    else "开始基于 PRD 与仓库代码编制技术设计 (TD)"
                ),
            },
        )
        runner = InvocationRunner(
            plan_store,
            self.store.root / "analysis",
            requirement_id,
            event_log=event_log,
        )
        try:
            with tempfile.TemporaryDirectory(prefix="af-req-td-") as temp:
                workspace = Path(temp)
                subprocess.run(["git", "-C", str(workspace), "init", "--quiet"], check=True)
                documents = workspace / "sources"
                documents.mkdir()
                images_dir = documents / "images"
                raw_dir = self.store.root / "sources"
                image_paths: list[Path] = []
                image_index_lines: list[str] = []

                for source in all_sources:
                    if source.kind == "image":
                        raw_bytes = pending_bytes.get(source.source_id)
                        if raw_bytes is None:
                            raw_path = raw_dir / source.sha256
                            if raw_path.is_file():
                                raw_bytes = raw_path.read_bytes()
                        if raw_bytes is not None:
                            images_dir.mkdir(exist_ok=True)
                            fname = image_filename(source)
                            dest = images_dir / fname
                            dest.write_bytes(raw_bytes)
                            image_paths.append(dest)
                            image_index_lines.append(
                                f"- `sources/images/{fname}`（原始文件名：{source.name}）"
                            )
                        continue
                    notes = "\n".join(f"> {n}" for n in source.notes)
                    parts = [f"# {source.name}"]
                    if notes:
                        parts.append(notes)
                    if source.content.strip():
                        parts.append(source.content.strip())
                    (documents / f"{source.source_id}.md").write_text(
                        "\n\n".join(parts) + "\n", encoding="utf-8"
                    )

                prd_md = render_enterprise_prd(record, record.plan)
                (workspace / "prd.md").write_text(prd_md, encoding="utf-8")

                planned_ids = {r.repo_id for r in record.plan.repositories}
                for candidate in record.candidates:
                    if candidate.repo_id in planned_ids:
                        self.validate_frozen_checkout(repositories[candidate.repo_id])
                        self._export_commit(
                            repositories[candidate.repo_id].path,
                            candidate.base_commit_sha,
                            workspace / "repos" / candidate.repo_id,
                            read_only=True,
                        )

                image_hint = (
                    "\n附带参考截图（请直接用 Read 工具或多模态输入查看）：\n"
                    + "\n".join(image_index_lines)
                    + "\n"
                    if image_index_lines
                    else ""
                )
                revision_parts: list[str] = []
                if is_revision:
                    revision_parts.append(f"当前版本技术设计（td.md）：\n{record.td_markdown[:8000]}")
                if feedback.strip():
                    revision_parts.append(f"人工审阅意见（请逐项吸收修订）：\n{feedback.strip()}")
                if added_image_names:
                    revision_parts.append("本轮新增参考截图：\n" + "\n".join(f"- {n}" for n in added_image_names))
                revision_block = "\n\n".join(revision_parts)

                writable_repos = [r.repo_id for r in record.plan.repositories if r.role == "write"]
                assembled = build_requirement_td_prompt(
                    record.title,
                    writable_repos=writable_repos,
                    image_hint=image_hint,
                    revision_block=revision_block,
                    role=resolved_role,
                )
                guidance_entry = frozen_analysis_config.values.get(f"prompts.{assembled.prompt_id}")
                if guidance_entry and isinstance(guidance_entry.value, str):
                    from dataclasses import replace

                    assembled = replace(assembled, guidance_block=guidance_entry.value)

                result = await runner.invoke(
                    adapter,
                    TaskDelegation(
                        run_id=requirement_id,
                        cycle=1,
                        step_key="R-TD",
                        mode="read_only",
                        objective="Author Stage 1 technical design document (td.md)",
                        prompt=assembled.render() + external_context,
                        workspace_path=workspace,
                        workspace_commit_sha=record.candidates[0].base_commit_sha,
                        output_dir=workspace,
                        role_name=resolved_role.role_name,
                        prompt_id=assembled.prompt_id,
                        trigger_reason="human_reject" if is_revision else "initial",
                        model=resolved_role.model,
                        reasoning_effort=resolved_role.reasoning_effort,
                        skills_used=[s.name for s in resolved_role.skills],
                        allowed_mcps=list(resolved_role.mcps),
                        agent_env_allowlist=role_resolver.config.external_resources.agent_env_allowlist,
                        mcp_governed=bool(role_resolver.config.external_resources.resources),
                        read_only_dirs=resolved_role.read_only_skill_dirs,
                        image_paths=image_paths,
                        timeout_sec=resolved_role.timeout_sec,
                        max_budget_usd=resolved_role.max_budget_usd,
                    ),
                )
                if result.record.exit_reason != ExitReason.SUCCEEDED:
                    raise ValueError(result.record.error_summary or "TD generation failed at R-TD.")
                td_text = result.text_output.strip()
                if not td_text:
                    raise ValueError("R-TD produced an empty technical design document.")
        except Exception as exc:
            event_log.append(
                "requirement.td_failed",
                step_key="R-TD",
                payload={"stage": "stage1", "error": str(exc), "message": f"技术设计生成失败：{exc}"},
            )
            raise

        if pending_sources:
            raw_dir = self.store.root / "sources"
            raw_dir.mkdir(parents=True, exist_ok=True)
            for src, data in pending_sources:
                dest = raw_dir / src.sha256
                if not dest.exists():
                    dest.write_bytes(data)

        def _commit_td(row: RequirementRecord) -> None:
            self._require_draft(row)
            if pending_sources:
                row.sources = [*row.sources, *(src for src, _ in pending_sources)]
            row.td_markdown = td_text + "\n"

        saved = self.store.update(requirement_id, _commit_td)
        event_log.append(
            "requirement.td_generated",
            step_key="R-TD",
            payload={
                "stage": "stage1",
                "message": f"{'已修订' if is_revision else '已生成'}技术设计文档 (TD)",
            },
        )
        return saved

    def approve(self, requirement_id: str, plan: DeliveryPlan) -> RequirementRecord:
        def freeze(record: RequirementRecord) -> None:
            self._require_draft(record)
            approved_plan = trusted_plan(record, plan, freezing=True)
            verify_plan(record, approved_plan)
            repositories = self._frozen_repositories(record)
            roles = {item.repo_id: item.role for item in approved_plan.repositories}
            for repo in record.candidates:
                if repo.repo_id not in roles:
                    continue
                checkout = repositories[repo.repo_id]
                self.validate_frozen_checkout(checkout)
                self._resolve_commit(checkout.path, repo.base_commit_sha)
                if roles[repo.repo_id] == "write":
                    build = record.builds.get(repo.repo_id)
                    cfg = build.project if build else project_commands(checkout, repo.base_commit_sha)
                    check_test_script(repo.repo_id, cfg)
            record.plan = approved_plan
            record.approved_at = utc_now_iso()
            record.run_ids = {
                repo.repo_id: new_id("run") for repo in plan.repositories if repo.role == "write"
            }

        project = self.store.get_project(self.store.get(requirement_id).project_id)
        approved = self.store.update(requirement_id, freeze, side_effect=lambda conn, row: enqueue_publications(conn, row, project, "on_spec_frozen"))
        writable = [repo.repo_id for repo in plan.repositories if repo.role == "write"]
        self._event_log(requirement_id).append(
            "requirement.plan_approved",
            step_key="R-Plan",
            payload={
                "stage": "stage1",
                "message": f"已冻结规格 v{approved.version}，改动仓库：{', '.join(writable)}",
            },
        )
        return approved

    def revise(self, requirement_id: str, *, revised_id: str | None = None) -> RequirementRecord:
        next_id = revised_id or new_id("req")
        with self._freeze_pins(next_id) as pins:
            return self._revise_with_freeze(requirement_id, next_id, pins)

    def _revise_with_freeze(self, requirement_id: str, next_id: str, pins: list[tuple[ManagedRepo, str, str]]) -> RequirementRecord:
        record = self.store.get(requirement_id)
        if not record.approved_at:
            raise ValueError("Edit the draft plan before approval.")
        candidates: list[Candidate] = []
        repositories = self._frozen_repositories(record)
        for repo in sorted(record.candidates, key=lambda item: item.managed_repo_id or item.repo_id):
            if repo.source_mode == "managed":
                selection = CandidateRequest(repo_id=repo.repo_id, base_ref=repo.base_ref, target_ref=repo.target_ref, role=repo.role)
                candidates.append(self.freeze_managed(record.project_id, repositories[repo.repo_id], selection, repo.role,
                                                      record.entry_mode == "verify" and repo.role == "write", next_id, pins))
                continue
            if record.entry_mode == "verify" and repo.role == "write":
                target_ref = repo.target_ref or "HEAD"
                target_sha = self._resolve_commit(repo.path, target_ref)
                auto_base = repo.base_ref == repo.base_commit_sha[:12]
                if auto_base:
                    base_sha = GitManager(repo.path).detect_default_base_ref(target_sha)
                    base_ref = base_sha[:12]
                else:
                    base_ref = repo.base_ref
                    base_sha = self._resolve_commit(repo.path, base_ref)
                candidates.append(
                    repo.model_copy(
                        update={
                            "base_ref": base_ref,
                            "base_commit_sha": base_sha,
                            "target_ref": target_ref,
                            "target_commit_sha": target_sha,
                        }
                    )
                )
            else:
                candidates.append(
                    repo.model_copy(
                        update={"base_commit_sha": self._resolve_commit(repo.path, repo.base_ref)}
                    )
                )
        if record.entry_mode == "verify":
            for candidate in candidates:
                if candidate.role == "write":
                    validate_range(candidate)
        order = {item.repo_id: index for index, item in enumerate(record.candidates)}
        candidates.sort(key=lambda item: order[item.repo_id])
        is_direct = record.entry_mode != "standard"
        new_run_ids = (
            {repo.repo_id: new_id("run") for repo in record.plan.repositories if repo.role == "write"}
            if is_direct and record.plan is not None
            else {}
        )
        def side_effect(conn, row):
            self._check_frozen_bindings(conn, row)
            supersede_production(conn, requirement_id)

        revised = self.store.create(
            record.model_copy(
                update={
                    "requirement_id": next_id,
                    "builds": freeze_builds(self._repositories(record.project_id), candidates),
                    "request_digest": None,
                    "previous_requirement_id": requirement_id,
                    "lineage_id": record.lineage_id or requirement_id,
                    "version": record.version + 1,
                    "created_at": utc_now_iso(),
                    "td_markdown": "",
                    "approved_at": utc_now_iso() if is_direct else None,
                    "candidates": candidates,
                    "run_ids": new_run_ids,
                    "evidence": {},
                    "deliveries": {},
                    "pending_deliveries": {},
                    "dispatch_error": None,
                    "e2e_snapshot_revision": record.e2e_snapshot_revision + 1,
                    "external_drift": [],
                    "external_test_baseline": {},
                }
            ),
            side_effect=side_effect,
        )
        self._event_log(revised.requirement_id).append(
            "requirement.created",
            step_key="R-Revise",
            payload={
                "stage": (
                    "stage3"
                    if revised.entry_mode == "verify"
                    else ("stage2" if is_direct else "stage1")
                ),
                "message": f"从 v{record.version} 创建修订 v{revised.version}",
            },
        )
        return revised
