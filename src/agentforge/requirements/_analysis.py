"""Multi-repository requirement impact analysis and PRD generation."""

from __future__ import annotations

import json
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel

from agentforge.adapters.base import ExitReason, TaskDelegation
from agentforge.adapters.runner import InvocationRunner
from agentforge.config.loader import (
    build_role_resolver,
)
from agentforge.contracts.base import to_strict_json_schema
from agentforge.control.resolver import make_project_id
from agentforge.kernel.store import SqliteStateStore
from agentforge.prompts.analyst import (
    build_impact_selection_prompt,
    build_repair_dependencies_prompt,
    build_repair_plan_prompt,
    build_requirement_plan_prompt,
)
from agentforge.prompts.assembler import AssembledPrompt
from agentforge.requirements._external_sources import fetch_references, trusted_plan
from agentforge.requirements.models import (
    DeliveryPlan,
    RepositoryDependency,
    RequirementRecord,
    SourceDocument,
)
from agentforge.requirements.plan import (
    verify_plan_structure,
    verify_repository_dependencies,
)
from agentforge.requirements.prd import (
    render_enterprise_prd,
)
from agentforge.requirements.sources import image_filename, read_source
from agentforge.reviews.versions import SHARED, ReviewDatabase

DEPENDENCY_RULES = (
    "dependencies 仅用于声明必须串行的跨仓执行顺序（consumer 需等待 producer 产出受验提交后才能启动），"
    "producer 和 consumer 必须是两个不同的改动仓（role=write）的 repo_id。"
    "共享接口约定写入 contracts，通过共享契约可并行的仓库无需写入 dependencies，留空列表即可。"
)


class CandidateSelection(BaseModel):
    repo_ids: list[str]


class DependencyRepair(BaseModel):
    dependencies: list[RepositoryDependency]


class RequirementAnalysisMixin:
    async def analyze(
        self,
        requirement_id: str,
        feedback: str = "",
        images: Sequence[tuple[str, bytes]] = (),
    ) -> RequirementRecord:
        record = self.store.get(requirement_id)
        self._require_draft(record)

        # Stage new review images in memory first; persist only after analysis succeeds.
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
            "analyst", entry_mode=record.entry_mode, step_key="R-Analyze", mode="read_only"
        )
        adapter = self.workflow.adapter_factory(resolved_role.cli)
        analysis_cfg_path = self.analysis_configuration_path(requirement_id)
        analysis_cfg_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=analysis_cfg_path.parent, delete=False) as handle:
            temp_cfg = Path(handle.name)
            try:
                handle.write(frozen_analysis_config.model_dump_json().encode("utf-8"))
                handle.close()
                temp_cfg.replace(analysis_cfg_path)
            finally:
                temp_cfg.unlink(missing_ok=True)
        analysis_snap_path = self.store.root / "analysis" / "runs" / requirement_id / "role_snapshot.json"
        analysis_snap_path.parent.mkdir(parents=True, exist_ok=True)
        analysis_snap_path.write_text(
            json.dumps(role_resolver.build_snapshot(load_skills=True), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        plan_store = SqliteStateStore(self.store.db_path)
        event_log = self._event_log(requirement_id)
        is_revision = bool((feedback.strip() or added_image_names) and record.plan is not None)
        event_log.append(
            "requirement.analysis_started",
            step_key="R-Analyze",
            payload={
                "stage": "stage1",
                "message": (
                    f"根据审阅意见修订统一 PRD{f'（附 {len(added_image_names)} 张新截图）' if added_image_names else ''}"
                    if is_revision
                    else f"开始只读分析 {len(all_sources)} 份资料与 {len(record.candidates)} 个候选仓库"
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
            external_context, observed = await fetch_references(record, resolved_role)
            references = {(ref.resource_id, ref.doc_id): ref for ref in observed}
            with tempfile.TemporaryDirectory(prefix="af-requirement-") as temp:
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

                profiles = [candidate.model_dump(exclude={"path"}) for candidate in record.candidates]
                (workspace / "repositories.json").write_text(
                    json.dumps(profiles, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                image_hint = (
                    "\n附带参考截图（请务必直接用 Read 工具或多模态输入查看这些图片，提取其中的页面布局、文案、交互或流程变更要求）：\n"
                    + "\n".join(image_index_lines)
                    + "\n"
                    if image_index_lines
                    else ""
                )

                async def invoke(
                    step: str,
                    assembled: AssembledPrompt,
                    schema: type[BaseModel],
                    *,
                    trigger_reason: str = "initial",
                ):
                    step_role = role_resolver.resolve_for_step(
                        "analyst", entry_mode=record.entry_mode,
                        step_key="R-Analyze" if step == "R-Plan" else step, mode="read_only",
                    )
                    result = await runner.invoke(
                        adapter,
                        TaskDelegation(
                            run_id=requirement_id,
                            cycle=1,
                            step_key=step,
                            mode="read_only",
                            objective=step,
                            prompt=assembled.render() + (external_context if step in {"R-Plan", "R-RepairPlan"} else ""),
                            workspace_path=workspace,
                            workspace_commit_sha=record.candidates[0].base_commit_sha,
                            output_dir=workspace,
                            role_name=resolved_role.role_name,
                            prompt_id=assembled.prompt_id,
                            trigger_reason=trigger_reason,
                            model=resolved_role.model,
                            reasoning_effort=resolved_role.reasoning_effort,
                            skills_used=[s.name for s in resolved_role.skills],
                            allowed_mcps=list(step_role.mcps),
                            agent_env_allowlist=role_resolver.config.external_resources.agent_env_allowlist,
                            mcp_governed=bool(role_resolver.config.external_resources.resources),
                            read_only_dirs=resolved_role.read_only_skill_dirs,
                            image_paths=image_paths,
                            output_schema=to_strict_json_schema(schema),
                            timeout_sec=resolved_role.timeout_sec,
                            max_budget_usd=resolved_role.max_budget_usd,
                        ),
                    )
                    if (
                        result.record.exit_reason != ExitReason.SUCCEEDED
                        or result.structured_output is None
                    ):
                        raise ValueError(
                            result.record.error_summary or f"Requirement analysis failed at {step}."
                        )
                    references.update({(ref.resource_id, ref.doc_id): ref for ref in result.external_references})
                    return schema.model_validate(result.structured_output)

                if len(record.candidates) == 1:
                    shortlist = {record.candidates[0].repo_id}
                else:
                    shortlist = {repo.repo_id for repo in record.candidates if repo.role != "suggest"}
                    if any(repo.role == "suggest" for repo in record.candidates):
                        selection = await invoke(
                            "R-Impact",
                            build_impact_selection_prompt(image_hint, role=resolved_role),
                            CandidateSelection,
                        )
                        candidate_ids = {repo.repo_id for repo in record.candidates}
                        shortlist.update(
                            set(CandidateSelection.model_validate(selection).repo_ids) & candidate_ids
                        )
                        event_log.append(
                            "requirement.impact_selected",
                            step_key="R-Impact",
                            payload={
                                "stage": "stage1",
                                "repos": sorted(shortlist),
                                "message": f"命中候选仓库：{', '.join(sorted(shortlist)) or '无'}",
                            },
                        )
                if not shortlist:
                    raise ValueError(
                        "No repository matched the requirement. Select the target repositories directly."
                    )
                for candidate in record.candidates:
                    if candidate.repo_id in shortlist:
                        self.validate_frozen_checkout(repositories[candidate.repo_id])
                        self._export_commit(
                            repositories[candidate.repo_id].path,
                            candidate.base_commit_sha,
                            workspace / "repos" / candidate.repo_id,
                        )

                revision_block = ""
                if is_revision and record.plan is not None:
                    prev_prd = render_enterprise_prd(record, record.plan)
                    added_img_note = (
                        "\n本轮审阅新附带截图（请重点查看并按图调整）：\n"
                        + "\n".join(f"- {item}" for item in added_image_names)
                        + "\n"
                        if added_image_names
                        else ""
                    )
                    revision_block = (
                        f"\n上一版 PRD 草稿：\n{prev_prd}\n"
                        f"审阅者提出的修改意见（请严格落实并保留未要求修改的已确认结论）：\n"
                        f"{feedback.strip() or '请对照本轮新附带截图调整 PRD。'}\n"
                        f"{added_img_note}"
                    )

                single_repo = len(shortlist) == 1
                only_repo_id = next(iter(shortlist)) if single_repo else None
                plan_prompt = build_requirement_plan_prompt(
                    record.title,
                    single_repo_id=only_repo_id,
                    image_hint=image_hint,
                    dependency_rules=DEPENDENCY_RULES,
                    revision_block=revision_block,
                    role=resolved_role,
                )

                plan = self._normalize_single_repo_plan(
                    await invoke(
                        "R-Plan",
                        plan_prompt,
                        DeliveryPlan,
                        trigger_reason="human_reject" if is_revision else "initial",
                    )
                )
                try:
                    verify_repository_dependencies(plan)
                except ValueError as exc:
                    context = plan.model_dump(
                        mode="json", include={"repositories", "contracts", "dependencies"}
                    )
                    repaired = await invoke(
                        "R-RepairDependencies",
                        build_repair_dependencies_prompt(
                            DEPENDENCY_RULES,
                            str(exc),
                            json.dumps(context, ensure_ascii=False),
                            role=resolved_role,
                        ),
                        DependencyRepair,
                        trigger_reason="plan_retry",
                    )
                    plan = plan.model_copy(update={"dependencies": repaired.dependencies})
                    verify_repository_dependencies(plan)

                try:
                    verify_plan_structure(record, plan)
                except ValueError as exc:
                    plan = self._normalize_single_repo_plan(
                        await invoke(
                            "R-RepairPlan",
                            build_repair_plan_prompt(
                                str(exc),
                                plan.model_dump_json(),
                                role=resolved_role,
                            ),
                            DeliveryPlan,
                            trigger_reason="plan_retry",
                        )
                    )
                    verify_plan_structure(record, plan)
        except Exception as exc:
            event_log.append(
                "requirement.analysis_failed",
                step_key="R-Analyze",
                payload={"stage": "stage1", "message": str(exc)},
            )
            raise

        sanitized_plan = plan.model_copy(
            update={
                "acceptance": [
                    ac.model_copy(update={"command": None}) for ac in plan.acceptance
                ],
                "clarifications": [
                    c.model_copy(update={"id": c.id.strip() or f"Q-{idx}"})
                    for idx, c in enumerate(plan.clarifications, start=1)
                ],
            }
        )
        if pending_sources:
            raw_dir = self.store.root / "sources"
            raw_dir.mkdir(exist_ok=True)
            for src, data in pending_sources:
                (raw_dir / src.sha256).write_bytes(data)

        def _commit_analysis(row: RequirementRecord) -> None:
            self._require_draft(row)
            if pending_sources:
                row.sources.extend(src for src, _ in pending_sources)
            row.plan = trusted_plan(row, sanitized_plan, references=list(references.values()))

        saved = self.store.update(requirement_id, _commit_analysis)
        event_log.append(
            "requirement.plan_generated",
            step_key="R-Plan",
            payload={
                "stage": "stage1",
                "message": (
                    f"{'已修订' if is_revision else '已生成'}统一 PRD：{len(sanitized_plan.requirements)} 条需求、"
                    f"{len(sanitized_plan.acceptance)} 项验收、{len(sanitized_plan.clarifications)} 项澄清"
                ),
            },
        )
        return saved
