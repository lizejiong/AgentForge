"""Coordinate an approved requirement without taking ownership of its child Runs."""

from __future__ import annotations

import asyncio
import fcntl
import json
import re
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel

from agentforge.adapters.base import ExitReason, TaskDelegation
from agentforge.adapters.runner import InvocationRunner
from agentforge.config.loader import (
    build_role_resolver,
    inspect_repo_commands,
    load_config,
    resolve_org_config_path,
)
from agentforge.contracts.base import to_strict_json_schema
from agentforge.control.controller import WorkflowController
from agentforge.control.models import FrozenRunSpec, RunRequest
from agentforge.control.resolver import make_project_id
from agentforge.kernel.command_runner import CommandRunner
from agentforge.kernel.git_manager import GitError, GitManager
from agentforge.kernel.lock import RunLockBusyError
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.store import EventLog, SqliteStateStore, new_id, utc_now_iso
from agentforge.prompts.analyst import (
    build_impact_selection_prompt,
    build_repair_dependencies_prompt,
    build_repair_plan_prompt,
    build_requirement_plan_prompt,
    build_requirement_td_prompt,
)
from agentforge.prompts.assembler import AssembledPrompt
from agentforge.requirements.models import (
    AcceptanceItem,
    BusinessProject,
    Candidate,
    CandidateRequest,
    DeliveryPlan,
    EvidenceAttachment,
    EvidenceRecord,
    IntegrationEvidence,
    IntegrationProgress,
    PlannedRepository,
    Repository,
    RepositoryDependency,
    RepositoryProgress,
    RequirementItem,
    RequirementRecord,
    RequirementRequest,
    RequirementStatus,
    RequirementSummary,
    SourceDocument,
)
from agentforge.requirements.plan import (
    repository_acceptance,
    verify_plan,
    verify_plan_structure,
    verify_repository_dependencies,
)
from agentforge.requirements.prd import (
    render_enterprise_prd,
    render_repo_context,
    render_repo_prd,
)
from agentforge.requirements.sources import image_filename, read_source
from agentforge.requirements.store import RequirementStore
from agentforge.requirements.workspace import (
    export_commit,
    make_writable_and_remove,
    repository_root,
)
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


class RequirementController:
    def __init__(self, workflow: WorkflowController, store: RequirementStore | None = None) -> None:
        self.workflow = workflow
        self.store = store or RequirementStore()
        self._controllers: dict[Path, WorkflowController] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._rescan_needed: set[str] = set()

    def event_log_path(self, requirement_id: str) -> Path:
        return self.store.root / "requirements" / requirement_id / "events.jsonl"

    def analysis_configuration_path(self, requirement_id: str) -> Path:
        return self.store.root / "analysis" / "runs" / requirement_id / "configuration_snapshot.json"

    def is_dispatching(self, requirement_id: str) -> bool:
        worker = self._workers.get(requirement_id)
        return bool(worker and not worker.done())

    def _event_log(self, requirement_id: str) -> EventLog:
        return EventLog(self.event_log_path(requirement_id), run_id=requirement_id)

    def ensure_default_project(self) -> tuple[BusinessProject, str]:
        root = repository_root(self.workflow.default_repo_root)
        for existing in self.store.projects():
            for repo in existing.repositories:
                if repo.path.resolve() == root:
                    return existing, repo.repo_id
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", root.name).strip("-_")[:48] or "workspace"
        if not slug[0].isalnum():
            slug = f"p-{slug}"[:64]
        git = GitManager(root)
        orig_branch, _ = git.ensure_valid_non_empty_repo()
        base_ref = orig_branch if orig_branch and orig_branch != "HEAD" else "HEAD"
        project_id = slug
        existing_ids = {p.project_id for p in self.store.projects()}
        suffix = 2
        while project_id in existing_ids:
            project_id = f"{slug[:56]}-{suffix}"
            suffix += 1
        saved = self.save_project(
            BusinessProject(
                project_id=project_id,
                name=root.name,
                repositories=[
                    Repository(
                        repo_id=slug,
                        path=root,
                        base_ref=base_ref,
                        description="当前本地工作区",
                    )
                ],
            )
        )
        return saved, slug

    def save_project(self, project: BusinessProject) -> BusinessProject:
        repositories: list[Repository] = []
        for repo in project.repositories:
            root = repository_root(repo.path)
            self._resolve_commit(root, repo.base_ref)
            repositories.append(repo.model_copy(update={"path": root}))
        if len({repo.repo_id for repo in repositories}) != len(repositories):
            raise ValueError("Repository identifiers must be unique in a business project.")
        if len({repo.path for repo in repositories}) != len(repositories):
            raise ValueError("Register each local repository only once per business project.")
        if len({p.id for p in project.integration_presets}) != len(project.integration_presets):
            raise ValueError("Integration preset identifiers must be unique in a business project.")
        return self.store.save_project(project.model_copy(update={"repositories": repositories}))

    def projects_with_readiness(self) -> dict[str, object]:
        projects = self.store.projects()
        readiness: dict[str, dict[str, object]] = {}
        for proj in projects:
            for repo in proj.repositories:
                readiness[f"{proj.project_id}:{repo.repo_id}"] = inspect_repo_commands(repo.path)
        org_path = resolve_org_config_path()
        return {
            "projects": projects,
            "repo_readiness": readiness,
            "default_repo_readiness": inspect_repo_commands(self.workflow.default_repo_root),
            "org_config_path": str(org_path) if org_path else None,
        }

    def _repositories(self, project_id: str) -> dict[str, Repository]:
        return {repo.repo_id: repo for repo in self.store.get_project(project_id).repositories}

    @staticmethod
    def _frozen_repositories(record: RequirementRecord) -> dict[str, Repository]:
        return {
            item.repo_id: Repository(repo_id=item.repo_id, path=item.path, base_ref=item.base_ref)
            for item in record.candidates
        }

    @staticmethod
    def _resolve_commit(root: Path, ref: str) -> str:
        git = GitManager(root)
        sha = git.get_ref_sha(f"{ref}^{{commit}}") if not ref.startswith("-") else None
        if not sha:
            raise GitError(f"Cannot resolve base ref {ref!r} in {root.name}.")
        return sha

    @staticmethod
    def _build_lightweight_plan(
        request: RequirementRequest,
        candidates: list[Candidate],
        project: BusinessProject,
    ) -> DeliveryPlan:
        mode_desc = {
            "lite": "快速交付：跳过完整规格审批，仓内直接拆任务实现与验收",
            "verify": "独立验收：直接对目标分支提交执行代码审查、补测与验收",
        }.get(request.entry_mode, "需求交付")
        planned_repos = [
            PlannedRepository(
                repo_id=c.repo_id,
                role="reference" if c.role == "reference" else "write",
                scope=c.description.strip() or f"{c.repo_id} · {mode_desc}",
            )
            for c in candidates
        ]
        writable = [r.repo_id for r in planned_repos if r.role == "write"]
        selected_ids = {r.repo_id for r in planned_repos}
        acceptance: list[AcceptanceItem] = [
            AcceptanceItem(
                id=f"AC-{index}",
                description=(
                    f"{repo_id} 仓内审查、测试与验收通过"
                    if request.entry_mode == "verify"
                    else f"{repo_id} 完成实现并通过仓内审查与测试验收"
                ),
                req_ids=["REQ-1"],
                repo_ids=[repo_id],
                scope="repository",
                required=True,
            )
            for index, repo_id in enumerate(writable, start=1)
        ]
        presets_by_id = {p.id: p for p in project.integration_presets}
        int_index = 1
        for preset_id in request.integration_preset_ids:
            preset = presets_by_id.get(preset_id)
            if preset is None:
                continue
            preset_repos = [rid for rid in (preset.repo_ids or writable) if rid in selected_ids]
            if not preset_repos or not (set(preset_repos) & set(writable)):
                continue
            acceptance.append(
                AcceptanceItem(
                    id=f"AC-INT-{int_index}",
                    description=preset.name,
                    req_ids=["REQ-1"],
                    repo_ids=preset_repos,
                    scope="integration",
                    required=True,
                    command=preset.command,
                )
            )
            int_index += 1
        return DeliveryPlan(
            goal=request.title,
            repositories=planned_repos,
            requirements=[
                RequirementItem(
                    id="REQ-1",
                    title=request.title,
                    description=request.description.strip() or request.title,
                    repo_ids=writable,
                )
            ],
            acceptance=acceptance,
        )

    def create(
        self, request: RequirementRequest, files: Sequence[tuple[str, bytes]]
    ) -> RequirementRecord:
        project = self.store.get_project(request.project_id)
        repositories = {repo.repo_id: repo for repo in project.repositories}
        selected = request.candidates or [
            CandidateRequest(repo_id=repo_id) for repo_id in repositories
        ]
        if not selected or len({repo.repo_id for repo in selected}) != len(selected):
            raise ValueError(
                "Select at least one repository. Each repository may be selected once."
            )
        candidates: list[Candidate] = []
        for selection in selected:
            repo = repositories[selection.repo_id]
            role = (
                "write"
                if selection.role == "suggest" and (request.entry_mode != "standard" or len(selected) == 1)
                else selection.role
            )
            if request.entry_mode == "verify" and role == "write":
                target_ref = (selection.target_ref or "HEAD").strip() or "HEAD"
                target_sha = self._resolve_commit(repo.path, target_ref)
                explicit_base = (selection.base_ref or "").strip()
                if explicit_base:
                    base_ref = explicit_base
                    base_sha = self._resolve_commit(repo.path, base_ref)
                else:
                    base_sha = GitManager(repo.path).detect_default_base_ref(target_sha)
                    base_ref = base_sha[:12]
            else:
                base_ref = (selection.base_ref or repo.base_ref).strip() or repo.base_ref
                base_sha = self._resolve_commit(repo.path, base_ref)
                target_ref = None
                target_sha = None
            candidates.append(
                Candidate(
                    repo_id=repo.repo_id,
                    base_ref=base_ref,
                    role=role,
                    base_commit_sha=base_sha,
                    target_ref=target_ref,
                    target_commit_sha=target_sha,
                    path=repo.path,
                    description=repo.description,
                )
            )

        if request.entry_mode != "standard" and not any(c.role == "write" for c in candidates):
            raise ValueError("Select at least one target repository (write role).")

        source_files = list(files)
        if request.description.strip():
            source_files.append(("需求说明.md", request.description.encode("utf-8")))
        if request.entry_mode == "verify" and not source_files:
            source_files.append(
                (
                    "验收说明.md",
                    f"# {request.title}\n\n对所选仓库的指定提交执行独立审查、补测与验收。\n".encode(
                        "utf-8"
                    ),
                )
            )
        sources = [
            read_source(f"S{index}", name, data)
            for index, (name, data) in enumerate(source_files, start=1)
        ]
        has_usable_input = any(
            source.kind == "image" or bool(source.content.strip()) for source in sources
        )
        if not has_usable_input:
            raise ValueError("请提供需求说明、上传文档或粘贴截图。")
        raw_dir = self.store.root / "sources"
        raw_dir.mkdir(exist_ok=True)
        for source, (_, data) in zip(sources, source_files, strict=True):
            (raw_dir / source.sha256).write_bytes(data)

        plan: DeliveryPlan | None = None
        approved_at: str | None = None
        run_ids: dict[str, str] = {}
        if request.entry_mode != "standard":
            plan = self._build_lightweight_plan(request, candidates, project)
            approved_at = utc_now_iso()
            run_ids = {c.repo_id: new_id("run") for c in candidates if c.role == "write"}

        created = self.store.create(
            RequirementRecord(
                **request.model_dump(exclude={"candidates"}),
                requirement_id=new_id("req"),
                created_at=utc_now_iso(),
                candidates=candidates,
                sources=sources,
                plan=plan,
                approved_at=approved_at,
                run_ids=run_ids,
            )
        )
        mode_labels = {
            "standard": "标准交付",
            "lite": "快速交付",
            "verify": "独立验收",
        }
        start_stage = (
            "stage3"
            if created.entry_mode == "verify"
            else ("stage2" if created.entry_mode == "lite" else "stage1")
        )
        self._event_log(created.requirement_id).append(
            "requirement.created",
            step_key="R-Analyze" if created.entry_mode == "standard" else "R-Create",
            payload={
                "stage": start_stage,
                "entry_mode": created.entry_mode,
                "message": (
                    f"以「{mode_labels.get(created.entry_mode, created.entry_mode)}」模式创建，"
                    f"导入 {len(sources)} 份资料，选择 {len(candidates)} 个仓库"
                ),
            },
        )
        return created

    def get_source_raw(self, requirement_id: str, source_id: str) -> tuple[bytes, str, str]:
        record = self.store.get(requirement_id)
        source = next((s for s in record.sources if s.source_id == source_id), None)
        if source is None:
            raise KeyError(f"Source not found: {source_id}")
        if source.kind != "image":
            raise ValueError(f"Source {source_id} is not an image.")
        raw_path = self.store.root / "sources" / source.sha256
        if not raw_path.is_file():
            raise KeyError(f"Raw source file missing: {source_id}")
        return raw_path.read_bytes(), source.media_type, source.name

    def get_evidence_attachment_raw(
        self, requirement_id: str, attachment_id: str
    ) -> tuple[bytes, str, str]:
        record = self.store.get(requirement_id)
        for ev in record.evidence.values():
            for att in ev.attachments:
                if att.attachment_id == attachment_id:
                    raw_path = self.store.root / "sources" / att.sha256
                    if not raw_path.is_file():
                        raise KeyError(f"Raw attachment file missing: {attachment_id}")
                    return raw_path.read_bytes(), att.media_type, att.name
        raise KeyError(f"Evidence attachment not found: {attachment_id}")

    def _export_requirement_images(self, record: RequirementRecord) -> list[Path]:
        images = [s for s in record.sources if s.kind == "image"]
        if not images:
            return []
        image_dir = self.store.root / "requirements" / record.requirement_id / "images"
        image_dir.mkdir(parents=True, exist_ok=True)
        raw_dir = self.store.root / "sources"
        exported: list[Path] = []
        for img in images:
            src = raw_dir / img.sha256
            if not src.is_file():
                continue
            dest = image_dir / image_filename(img)
            if not dest.is_file():
                dest.write_bytes(src.read_bytes())
            exported.append(dest)
        return exported

    @staticmethod
    def _require_draft(record: RequirementRecord) -> None:
        if record.approved_at:
            raise ValueError(
                "The delivery plan is approved. Create a revision to change the approved scope."
            )

    @staticmethod
    def _normalize_single_repo_plan(plan: DeliveryPlan) -> DeliveryPlan:
        """When only a single writable repository is in scope, coerce integration ACs to repository scope and drop dependencies."""
        if len(plan.repositories) != 1 or plan.repositories[0].role != "write":
            return plan
        only_repo_id = plan.repositories[0].repo_id
        normalized_acs = [
            ac.model_copy(update={"scope": "repository", "repo_ids": [only_repo_id], "command": ""})
            if ac.scope == "integration"
            else ac
            for ac in plan.acceptance
        ]
        return plan.model_copy(update={"acceptance": normalized_acs, "dependencies": []})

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
        )
        review_db = ReviewDatabase()
        if analysis_repo_root is not None:
            analysis_scope = make_project_id(analysis_repo_root)
            review_db.migrate(role_resolver, analysis_scope)
        else:
            analysis_scope = SHARED
        frozen_analysis_config = review_db.snapshot(role_resolver, analysis_scope)
        role_resolver = frozen_analysis_config.apply(role_resolver)
        resolved_role = role_resolver.resolve("analyst")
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
                    result = await runner.invoke(
                        adapter,
                        TaskDelegation(
                            run_id=requirement_id,
                            cycle=1,
                            step_key=step,
                            mode="read_only",
                            objective=step,
                            prompt=assembled.render(),
                            workspace_path=workspace,
                            workspace_commit_sha=record.candidates[0].base_commit_sha,
                            output_dir=workspace,
                            role_name=resolved_role.role_name,
                            prompt_id=assembled.prompt_id,
                            trigger_reason=trigger_reason,
                            model=resolved_role.model,
                            reasoning_effort=resolved_role.reasoning_effort,
                            skills_used=[s.name for s in resolved_role.skills],
                            allowed_mcps=list(resolved_role.mcps),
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
                        export_commit(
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
                    ac.model_copy(update={"command": ""}) for ac in plan.acceptance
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
            row.plan = sanitized_plan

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

    def save_plan(self, requirement_id: str, plan: DeliveryPlan) -> RequirementRecord:
        def save(record: RequirementRecord) -> None:
            self._require_draft(record)
            record.plan = plan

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
        )
        review_db = ReviewDatabase()
        if analysis_repo_root is not None:
            analysis_scope = make_project_id(analysis_repo_root)
            review_db.migrate(role_resolver, analysis_scope)
        else:
            analysis_scope = SHARED
        frozen_analysis_config = review_db.snapshot(role_resolver, analysis_scope)
        role_resolver = frozen_analysis_config.apply(role_resolver)
        resolved_role = role_resolver.resolve("planner")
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
                        export_commit(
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
                        prompt=assembled.render(),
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
            verify_plan(record, plan)
            repositories = self._frozen_repositories(record)
            for repo in record.candidates:
                if any(item.repo_id == repo.repo_id for item in plan.repositories):
                    self._resolve_commit(repositories[repo.repo_id].path, repo.base_commit_sha)
            record.plan = plan
            record.approved_at = utc_now_iso()
            record.run_ids = {
                repo.repo_id: new_id("run") for repo in plan.repositories if repo.role == "write"
            }

        approved = self.store.update(requirement_id, freeze)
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

    def revise(self, requirement_id: str) -> RequirementRecord:
        record = self.store.get(requirement_id)
        if not record.approved_at:
            raise ValueError("Edit the draft plan before approval.")
        candidates: list[Candidate] = []
        for repo in record.candidates:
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
        is_direct = record.entry_mode != "standard"
        new_run_ids = (
            {repo.repo_id: new_id("run") for repo in record.plan.repositories if repo.role == "write"}
            if is_direct and record.plan is not None
            else {}
        )
        revised = self.store.create(
            record.model_copy(
                update={
                    "requirement_id": new_id("req"),
                    "previous_requirement_id": requirement_id,
                    "version": record.version + 1,
                    "created_at": utc_now_iso(),
                    "td_markdown": "",
                    "approved_at": utc_now_iso() if is_direct else None,
                    "candidates": candidates,
                    "run_ids": new_run_ids,
                    "evidence": {},
                    "dispatch_error": None,
                }
            )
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

    def _controller(self, repo: Repository) -> WorkflowController:
        if not repo.path.is_dir():
            raise KeyError(f"Repository {repo.repo_id} is unavailable at {repo.path}.")
        if repo.path not in self._controllers:
            self._controllers[repo.path] = WorkflowController(
                repo.path,
                adapter_factory=self.workflow.adapter_factory,
                surface=self.workflow.surface,
                on_run_finished=self.child_finished,
            )
        return self._controllers[repo.path]

    def for_run(self, run_id: str) -> WorkflowController:
        match = self.store.find_run(run_id)
        if match is None:
            if self.workflow.store.get_run(run_id) is None:
                raise KeyError(f"Run not found: {run_id}")
            return self.workflow
        record, repo_id = match
        return self._controller(self._frozen_repositories(record)[repo_id])

    def child_finished(self, run_id: str) -> None:
        match = self.store.find_run(run_id)
        if match:
            self.launch(match[0].requirement_id)

    def launch(self, requirement_id: str) -> None:
        worker = self._workers.get(requirement_id)
        if worker and not worker.done():
            self._rescan_needed.add(requirement_id)
            return

        async def _run_loop() -> None:
            while True:
                self._rescan_needed.discard(requirement_id)
                try:
                    await self.advance(requirement_id)
                except (ValueError, KeyError, OSError, RuntimeError):
                    return
                if requirement_id not in self._rescan_needed:
                    return

        self._workers[requirement_id] = asyncio.create_task(_run_loop())

    @contextmanager
    def _dispatch_lock(self, requirement_id: str) -> Iterator[None]:
        directory = self.store.root / "requirements" / requirement_id
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "dispatch.lock").open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError(
                    f"Requirement {requirement_id} already has an active scheduler."
                ) from exc
            yield

    async def advance(self, requirement_id: str) -> None:
        record = self.store.get(requirement_id)
        if not record.approved_at or record.plan is None:
            raise ValueError("Approve the delivery plan before dispatching Runs.")
        with self._dispatch_lock(requirement_id):
            self.store.update(requirement_id, lambda row: setattr(row, "dispatch_error", None))
            try:
                await self._dispatch(record, record.plan)
            except (ValueError, KeyError, OSError, RuntimeError) as exc:
                message = str(exc)
                self.store.update(
                    requirement_id, lambda row: setattr(row, "dispatch_error", message)
                )

    async def _dispatch(self, record: RequirementRecord, plan: DeliveryPlan) -> None:
        repositories = self._frozen_repositories(record)
        dispatched: set[str] = set()
        active: dict[asyncio.Task[None], str] = {}
        while True:
            progress = {repo.repo_id: repo for repo in self._repository_progress(record, plan)}
            for scope in plan.repositories:
                current = progress[scope.repo_id]
                if (
                    scope.role != "write"
                    or scope.repo_id in dispatched
                    or current.status not in ("pending", "INIT")
                ):
                    continue
                dependencies = [
                    dep.producer
                    for dep in plan.dependencies
                    if dep.consumer == scope.repo_id
                ]
                if any(progress[upstream].status != "COMPLETED" for upstream in dependencies):
                    continue
                ctrl = self._controller(repositories[scope.repo_id])
                if record.entry_mode == "standard":
                    spec = self._repository_spec(record, plan, scope.repo_id, progress, repositories)
                    run_req = RunRequest(
                        project_id=ctrl.default_project.project_id,
                        requirement_text=record.title,
                        hitl_mode=record.hitl_mode,
                    )
                else:
                    spec, req_text = self._direct_repository_spec(
                        record, plan, scope.repo_id, progress, repositories
                    )
                    run_req = RunRequest(
                        project_id=ctrl.default_project.project_id,
                        entry_mode=record.entry_mode,
                        requirement_text=req_text,
                        hitl_mode=record.hitl_mode,
                    )
                run = ctrl.create_run(run_req, frozen=spec)
                self._event_log(record.requirement_id).append(
                    "requirement.repo_dispatched",
                    step_key=f"R-Dispatch:{scope.repo_id}",
                    payload={
                        "stage": "stage3" if record.entry_mode == "verify" else "stage2",
                        "repo_id": scope.repo_id,
                        "run_id": run.run_id,
                        "message": f"已启动 {scope.repo_id} 隔离运行（{run.run_id}）",
                    },
                )
                task = asyncio.create_task(self._execute_child(ctrl, run.run_id))
                active[task] = scope.repo_id
                dispatched.add(scope.repo_id)
            if not active:
                return
            done, _ = await asyncio.wait(active.keys(), return_when=asyncio.FIRST_COMPLETED)
            for finished in done:
                active.pop(finished, None)
                finished.result()

    @staticmethod
    async def _execute_child(ctrl: WorkflowController, run_id: str) -> None:
        try:
            await ctrl.execute_run(run_id)
        except RunLockBusyError:
            return
        except (KeyError, ValueError, OSError, RuntimeError) as exc:
            ctrl.store.update_run(run_id, status="FAILED", pause_context={"message": str(exc)})

    def _reference_paths_for(
        self,
        record: RequirementRecord,
        plan: DeliveryPlan,
        repo_id: str,
        progress: dict[str, RepositoryProgress],
        repositories: dict[str, Repository],
    ) -> tuple[dict[str, str], dict[str, str]]:
        refs = {
            repo.repo_id: repo.base_commit_sha
            for repo in record.candidates
            if repo.repo_id != repo_id
            and any(
                scope.repo_id == repo.repo_id and scope.role == "reference"
                for scope in plan.repositories
            )
        }
        for dependency in plan.dependencies:
            if dependency.consumer == repo_id:
                commit = progress[dependency.producer].verified_commit_sha
                if commit:
                    refs[dependency.producer] = commit
        reference_paths = {
            ref: str(self._snapshot(repositories[ref], sha)) for ref, sha in refs.items()
        }
        return refs, reference_paths

    def _project_agent_override(self, project_id: str) -> dict[str, object] | None:
        try:
            proj = self.store.get_project(project_id)
        except KeyError:
            return None
        if proj.agent is None:
            return None
        return proj.agent.to_merge_dict() or None

    def _direct_repository_spec(
        self,
        record: RequirementRecord,
        plan: DeliveryPlan,
        repo_id: str,
        progress: dict[str, RepositoryProgress],
        repositories: dict[str, Repository],
    ) -> tuple[FrozenRunSpec, str]:
        approved_repo = next(repo for repo in record.candidates if repo.repo_id == repo_id)
        _, reference_paths = self._reference_paths_for(record, plan, repo_id, progress, repositories)
        image_paths = [str(p) for p in self._export_requirement_images(record)]
        uploaded_excerpts = [
            f"## 附件：{source.name}\n\n{source.content.strip()}"
            for source in record.sources
            if source.kind == "text"
            and source.name not in ("需求说明.md", "验收说明.md")
            and source.content.strip()
        ]
        req_parts = [f"# {record.title}"]
        if record.description.strip():
            req_parts.append(record.description.strip())
        if uploaded_excerpts:
            req_parts.extend(uploaded_excerpts)
        req_text = "\n\n".join(req_parts)

        spec = FrozenRunSpec(
            requirement_id=record.requirement_id,
            version=record.version,
            run_id=record.run_ids[repo_id],
            base_ref=approved_repo.base_ref,
            base_commit_sha=approved_repo.base_commit_sha,
            entry_mode=record.entry_mode,  # type: ignore[arg-type]
            branch_start_sha=approved_repo.target_commit_sha if record.entry_mode == "verify" else None,
            submitted_commit_sha=approved_repo.target_commit_sha if record.entry_mode == "verify" else None,
            reference_paths=reference_paths,
            image_paths=image_paths,
            project_agent_override=self._project_agent_override(record.project_id),
        )
        return spec, req_text

    def _repository_spec(
        self,
        record: RequirementRecord,
        plan: DeliveryPlan,
        repo_id: str,
        progress: dict[str, RepositoryProgress],
        repositories: dict[str, Repository],
    ) -> FrozenRunSpec:
        approved_repo = next(repo for repo in record.candidates if repo.repo_id == repo_id)
        local = repository_acceptance(plan, repo_id)
        image_paths = [str(p) for p in self._export_requirement_images(record)]
        prd = render_repo_prd(record, plan, repo_id)
        context = render_repo_context(record, plan, repo_id, image_paths)
        refs, reference_paths = self._reference_paths_for(
            record, plan, repo_id, progress, repositories
        )
        provenance = {
            "requirement_id": record.requirement_id,
            "approved_at": record.approved_at,
            "repository": approved_repo.model_dump(exclude={"path"}),
            "references": refs,
            "sources": [
                {
                    "name": source.name,
                    "source_id": source.source_id,
                    "kind": source.kind,
                    "sha256": source.sha256,
                }
                for source in record.sources
            ],
        }
        return FrozenRunSpec(
            requirement_id=record.requirement_id,
            version=record.version,
            run_id=record.run_ids[repo_id],
            base_ref=approved_repo.base_ref,
            base_commit_sha=approved_repo.base_commit_sha,
            prd=prd,
            td=record.td_markdown,
            context=context,
            provenance=json.dumps(provenance, ensure_ascii=False, indent=2) + "\n",
            required_acs=[ac.id for ac in local if ac.required],
            optional_acs=[ac.id for ac in local if not ac.required],
            reference_paths=reference_paths,
            image_paths=image_paths,
            project_agent_override=self._project_agent_override(record.project_id),
        )

    def _snapshot(self, repo: Repository, commit: str) -> Path:
        # Commit-addressed snapshots are reused for the same registered repository.
        repo_key = make_project_id(repo.path)
        destination = self.store.root / "snapshots" / repo_key / commit
        if not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            tree = Path(tempfile.mkdtemp(dir=destination.parent))
            try:
                export_commit(repo.path, commit, tree, read_only=True)
                try:
                    tree.rename(destination)
                except OSError:
                    if not destination.is_dir():
                        raise
            finally:
                if tree.exists():
                    make_writable_and_remove(tree)
        return destination

    def _repository_progress(
        self, record: RequirementRecord, plan: DeliveryPlan
    ) -> list[RepositoryProgress]:
        repositories = self._frozen_repositories(record)
        candidates = {repo.repo_id: repo for repo in record.candidates}
        result = []
        for scope in plan.repositories:
            repo_id = scope.repo_id
            if scope.role == "reference":
                result.append(
                    RepositoryProgress(
                        repo_id=repo_id,
                        status="reference",
                        verified_commit_sha=candidates[repo_id].base_commit_sha,
                    )
                )
                continue
            try:
                ctrl = self._controller(repositories[repo_id])
            except (KeyError, OSError) as exc:
                result.append(
                    RepositoryProgress(
                        repo_id=repo_id,
                        run_id=record.run_ids.get(repo_id),
                        status="UNAVAILABLE",
                        detail=str(exc),
                    )
                )
                continue
            run_id = record.run_ids[repo_id]
            run = ctrl.store.get_run(run_id)
            if run is None:
                result.append(RepositoryProgress(repo_id=repo_id, status="pending"))
                continue
            snap = ctrl.get_status(run_id)
            valid = snap.status == "COMPLETED" and snap.report_valid is True
            status = "STALE" if snap.status == "COMPLETED" and not valid else snap.status
            detail = (
                snap.pause_context.get("message")
                or snap.pause_context.get("error")
                or snap.report_validity_detail
                or ""
            )
            result.append(
                RepositoryProgress(
                    repo_id=repo_id,
                    run_id=run_id,
                    status=status,
                    branch=snap.integration_branch,
                    verified_commit_sha=snap.verified_commit_sha if valid else None,
                    current_stage=snap.current_stage,
                    current_step=snap.current_step,
                    pause_kind=str(snap.pause_context.get("kind") or "") or None,
                    detail=detail,
                )
            )
        return result

    def status(self, requirement_id: str) -> RequirementStatus:
        record = self.store.get(requirement_id)
        return self._status_for_record(record)

    def _status_for_record(self, record: RequirementRecord) -> RequirementStatus:
        prd_markdown = render_enterprise_prd(record, record.plan) if record.plan is not None else ""
        if not record.approved_at or record.plan is None:
            return RequirementStatus(
                requirement=record,
                status="draft",
                prd_markdown=prd_markdown,
                repositories=[],
                integration=[],
            )
        repos = self._repository_progress(record, record.plan)
        versions = {
            repo.repo_id: repo.verified_commit_sha for repo in repos if repo.verified_commit_sha
        }
        integration = []
        for ac in record.plan.acceptance:
            if ac.scope != "integration":
                continue
            matrix = {repo: versions[repo] for repo in ac.repo_ids if repo in versions}
            evidence = record.evidence.get(ac.id)
            state = "pending"
            if evidence:
                state = (
                    "stale"
                    if matrix != evidence.versions
                    else ("passed" if evidence.passed else "failed")
                )
            integration.append(
                IntegrationProgress(
                    ac_id=ac.id, status=state, expected_versions=matrix, evidence=evidence
                )
            )
        required = {ac.id for ac in record.plan.acceptance if ac.required}
        repo_states = {repo.status for repo in repos if repo.status != "reference"}
        check_states = {check.status for check in integration if check.ac_id in required}
        if (
            record.dispatch_error
            or repo_states
            & {
                "ESCALATED",
                "FAILED",
                "CANCELED",
                "CANCEL_PENDING_CLEANUP",
                "STALE",
                "UNAVAILABLE",
            }
            or "failed" in check_states
        ):
            state = "blocked"
        elif "PAUSED_HITL" in repo_states:
            state = "waiting"
        elif repo_states == {"pending"}:
            state = "ready"
        elif repo_states != {"COMPLETED"}:
            state = "running"
        elif "stale" in check_states:
            state = "retest"
        elif check_states - {"passed"}:
            state = "integration"
        else:
            state = "accepted"
        return RequirementStatus(
            requirement=record,
            status=state,
            prd_markdown=prd_markdown,
            repositories=repos,
            integration=integration,
        )

    def list_summaries(self) -> list[RequirementSummary]:
        project_names = {p.project_id: p.name for p in self.store.projects()}
        return [self._summarize(record, project_names) for record in self.store.list()]

    def _summarize(
        self, record: RequirementRecord, project_names: dict[str, str]
    ) -> RequirementSummary:
        snap = self._status_for_record(record)
        writable = [r for r in snap.repositories if r.status != "reference"]
        repo_ids = [r.repo_id for r in writable] if writable else [c.repo_id for c in record.candidates]

        if snap.status == "draft":
            stage_states = {"stage1": "PAUSED_HITL" if record.plan else "RUNNING", "stage2": "PENDING", "stage3": "PENDING"}
            current_stage = "stage1"
            unresolved = sum(1 for c in (record.plan.clarifications if record.plan else []) if not c.decision.strip())
            if not record.plan:
                next_action = "待分析资料与规划"
            elif unresolved:
                next_action = f"{unresolved} 项澄清待确认"
            elif not record.td_markdown.strip():
                next_action = "待生成技术设计 (TD)"
            else:
                next_action = "待批准 PRD 与 TD"
        else:
            s2_statuses = []
            s3_statuses = []
            for r in writable:
                if r.status == "COMPLETED":
                    s2_statuses.append("COMPLETED")
                    s3_statuses.append("COMPLETED")
                elif r.status == "STALE":
                    s2_statuses.append("COMPLETED")
                    s3_statuses.append("PENDING_REVERIFY")
                elif r.status in ("pending", "INIT"):
                    s2_statuses.append("PENDING")
                    s3_statuses.append("PENDING")
                elif record.entry_mode == "verify" or r.current_stage == "stage3":
                    s2_statuses.append("COMPLETED")
                    s3_statuses.append(r.status)
                else:
                    s2_statuses.append(r.status)
                    s3_statuses.append("PENDING")

            def _agg(states: list[str]) -> str:
                if not states:
                    return "PENDING"
                if any(s in ("ESCALATED", "FAILED", "UNAVAILABLE") for s in states):
                    return "ESCALATED"
                if any(s in ("PAUSED_HITL", "PENDING_REVERIFY", "CANCEL_PENDING_CLEANUP") for s in states):
                    return "PAUSED_HITL"
                if all(s == "COMPLETED" for s in states):
                    return "COMPLETED"
                if any(s in ("RUNNING", "MERGING", "COMPLETED") for s in states):
                    return "RUNNING"
                return "PENDING"

            s2_state = "SKIPPED" if record.entry_mode == "verify" else _agg(s2_statuses)
            s3_state = _agg(s3_statuses)
            if snap.status == "accepted":
                s3_state = "COMPLETED"
            elif snap.status in ("integration", "retest"):
                s3_state = "PAUSED_HITL"
            elif any(c.status == "failed" for c in snap.integration):
                s3_state = "FAILED"
            s1_state = "COMPLETED" if record.entry_mode == "standard" else "SKIPPED"
            stage_states = {"stage1": s1_state, "stage2": s2_state, "stage3": s3_state}

            if record.entry_mode == "verify" or s2_state == "COMPLETED":
                current_stage = "stage3"
            else:
                current_stage = "stage2"

            paused_repo = next((r for r in writable if r.status == "PAUSED_HITL"), None)
            stale_repo = next((r for r in writable if r.status == "STALE"), None)
            blocked_repo = next(
                (r for r in writable if r.status in ("ESCALATED", "FAILED", "UNAVAILABLE", "CANCEL_PENDING_CLEANUP")),
                None,
            )
            failed_checks = [c for c in snap.integration if c.status == "failed"]
            stale_checks = [c for c in snap.integration if c.status == "stale"]
            pending_checks = [c for c in snap.integration if c.status == "pending"]

            if record.dispatch_error:
                next_action = "调度出错待处理"
            elif blocked_repo:
                next_action = f"{blocked_repo.repo_id} 需要处理"
            elif stale_repo:
                next_action = f"{stale_repo.repo_id} 报告过期待复验"
            elif failed_checks:
                next_action = f"{len(failed_checks)} 项跨仓联调失败"
            elif paused_repo:
                next_action = f"{paused_repo.repo_id} 待人工审批"
            elif snap.status == "ready":
                next_action = "待开始执行"
            elif snap.status == "running":
                running_repos = [r.repo_id for r in writable if r.status in ("RUNNING", "MERGING", "INIT")]
                next_action = f"{', '.join(running_repos[:2])} 执行中" if running_repos else "各仓执行中"
            elif snap.status == "retest":
                next_action = f"{len(stale_checks)} 项跨仓联调待复验"
            elif snap.status == "integration":
                next_action = f"{len(pending_checks)} 项跨仓联调待验证"
            else:
                next_action = "已完成验收"

        return RequirementSummary(
            requirement_id=record.requirement_id,
            title=record.title,
            project_id=record.project_id,
            project_name=project_names.get(record.project_id, record.project_id),
            entry_mode=record.entry_mode,
            version=record.version,
            created_at=record.created_at,
            approved_at=record.approved_at,
            status=snap.status,
            current_stage=current_stage,
            stage_states=stage_states,
            next_action=next_action,
            repo_ids=repo_ids,
            writable_count=len(writable) if writable else len(record.candidates),
            run_ids=record.run_ids,
        )

    async def reverify_repository(
        self, requirement_id: str, repo_id: str, *, background: bool = True
    ) -> RequirementStatus:
        record = self.store.get(requirement_id)
        if not record.approved_at or record.plan is None:
            raise ValueError("Approve the delivery plan before reverifying a repository.")
        if repo_id not in record.run_ids:
            raise KeyError(f"Repository {repo_id} does not have a dispatched Run in {requirement_id}.")
        ctrl = self._controller(self._frozen_repositories(record)[repo_id])
        res = await ctrl.reverify_run(record.run_ids[repo_id], background=background)
        if not res.ok:
            raise ValueError(res.message)
        return self.status(requirement_id)

    def _integration_check(
        self, snapshot: RequirementStatus, ac_id: str
    ) -> tuple[AcceptanceItem, dict[str, str]]:
        if snapshot.requirement.plan is None or not snapshot.requirement.approved_at:
            raise ValueError("The requirement has no approved plan.")
        ac = next(
            (
                ac
                for ac in snapshot.requirement.plan.acceptance
                if ac.id == ac_id and ac.scope == "integration"
            ),
            None,
        )
        if ac is None:
            raise KeyError(f"Integration check not found: {ac_id}")
        progress = next(check for check in snapshot.integration if check.ac_id == ac.id)
        if set(progress.expected_versions) != set(ac.repo_ids):
            raise ValueError(f"Wait for a valid verified commit from each repository in {ac_id}.")
        return ac, progress.expected_versions

    def record_evidence(
        self,
        requirement_id: str,
        evidence: IntegrationEvidence,
        images: Sequence[tuple[str, bytes]] = (),
    ) -> RequirementStatus:
        from hashlib import sha256 as _sha256

        from agentforge.requirements.sources import IMAGE_MEDIA_TYPES

        _, expected = self._integration_check(self.status(requirement_id), evidence.ac_id)
        if evidence.versions != expected:
            raise ValueError(
                f"Commit mismatch for {evidence.ac_id}. Expected {expected}. Observed {evidence.versions}."
            )
        attachments: list[EvidenceAttachment] = []
        if images:
            raw_dir = self.store.root / "sources"
            raw_dir.mkdir(parents=True, exist_ok=True)
            for idx, (filename, data) in enumerate(images, start=1):
                if not data:
                    continue
                ext = Path(filename or "screenshot.png").suffix.lower()
                if ext not in IMAGE_MEDIA_TYPES:
                    raise ValueError(
                        f"不支持的证据附件格式：{ext or filename}（仅支持 PNG/JPG/WebP 截图）"
                    )
                digest = _sha256(data).hexdigest()
                target = raw_dir / digest
                if not target.is_file():
                    target.write_bytes(data)
                attachments.append(
                    EvidenceAttachment(
                        attachment_id=new_id("att"),
                        name=filename or f"evidence-{idx}{ext}",
                        media_type=IMAGE_MEDIA_TYPES[ext],
                        sha256=digest,
                    )
                )
        self._save_evidence(
            requirement_id,
            EvidenceRecord(
                **evidence.model_dump(),
                origin="external",
                recorded_at=utc_now_iso(),
                attachments=attachments,
            ),
        )
        return self.status(requirement_id)

    def acceptance_overview(self, requirement_id: str) -> dict:
        import yaml

        from agentforge.contracts.verify import (
            AcceptanceReportArtifact,
            FindingsArtifact,
            TestReportArtifact,
        )

        snapshot = self.status(requirement_id)
        record = snapshot.requirement
        plan = record.plan
        if not record.approved_at or plan is None:
            return {
                "requirement_id": requirement_id,
                "status": snapshot.status,
                "summary": {
                    "repo_total": 0,
                    "repo_verified": 0,
                    "repo_ac_total": 0,
                    "repo_ac_verified": 0,
                    "repo_ac_failed": 0,
                    "integration_required_total": 0,
                    "integration_required_passed": 0,
                    "integration_failed": 0,
                    "test_total": 0,
                    "test_passed": 0,
                    "test_failed": 0,
                    "findings_total": 0,
                    "findings_open": 0,
                    "findings_blocking_open": 0,
                },
                "repositories": [],
            }

        repositories = self._frozen_repositories(record)
        candidates = {c.repo_id: c for c in record.candidates}
        scopes = {r.repo_id: r for r in plan.repositories}
        repo_rows: list[dict] = []

        repo_ac_total = 0
        repo_ac_verified = 0
        repo_ac_failed = 0
        test_total = 0
        test_passed = 0
        test_failed = 0
        findings_total = 0
        findings_open = 0
        findings_blocking_open = 0

        for repo_prog in snapshot.repositories:
            repo_id = repo_prog.repo_id
            scope = scopes.get(repo_id)
            cand = candidates.get(repo_id)
            row: dict = {
                "repo_id": repo_id,
                "role": scope.role if scope else "write",
                "scope": scope.scope if scope else "",
                "run_id": repo_prog.run_id,
                "status": repo_prog.status,
                "branch": repo_prog.branch,
                "base_ref": cand.base_ref if cand else None,
                "base_commit_sha": cand.base_commit_sha if cand else None,
                "submitted_commit_sha": None,
                "verified_commit_sha": repo_prog.verified_commit_sha,
                "report_valid": None,
                "report_validity_detail": None,
                "pause_kind": repo_prog.pause_kind,
                "changed_files_count": 0,
                "acceptance_passed": None,
                "result_line": "",
                "check_scope_line": "",
                "blocking_reasons": [],
                "verdicts": [],
                "fix_trail_count": 0,
                "test_summary": None,
                "findings_summary": None,
            }
            if repo_prog.status == "reference" or not repo_prog.run_id:
                repo_rows.append(row)
                continue

            try:
                ctrl = self._controller(repositories[repo_id])
                snap = ctrl.get_status(repo_prog.run_id)
            except (KeyError, OSError):
                repo_rows.append(row)
                continue

            row["submitted_commit_sha"] = snap.submitted_commit_sha
            row["verified_commit_sha"] = snap.verified_commit_sha
            row["report_valid"] = snap.report_valid
            row["report_validity_detail"] = snap.report_validity_detail

            try:
                diff = ctrl.get_diff(repo_prog.run_id, include_run_artifacts=False)
                row["changed_files_count"] = len(diff.changed_files)
            except Exception:
                pass

            def _load(rel_path: str, cls):
                try:
                    art = ctrl.get_artifact(repo_prog.run_id, rel_path)
                    raw = yaml.safe_load(art.content)
                    return cls.model_validate(raw) if raw else None
                except (FileNotFoundError, ValueError, KeyError):
                    return None

            acc = _load("verify/acceptance-report.yaml", AcceptanceReportArtifact)
            if acc is not None:
                row["acceptance_passed"] = acc.passed
                row["result_line"] = acc.result_line
                row["check_scope_line"] = acc.check_scope_line
                row["blocking_reasons"] = list(acc.blocking_reasons)
                row["fix_trail_count"] = len(acc.fix_trail)
                row["verdicts"] = [v.model_dump(mode="json") for v in acc.verdicts]
                for v in acc.verdicts:
                    repo_ac_total += 1
                    if v.status == "Verified":
                        repo_ac_verified += 1
                    elif v.status in ("Failed", "Unverifiable"):
                        repo_ac_failed += 1

            tr = _load("verify/test-report.yaml", TestReportArtifact)
            if tr is not None:
                row["test_summary"] = {
                    "total": tr.summary.total,
                    "passed": tr.summary.passed,
                    "failed": tr.summary.failed,
                    "skipped": tr.summary.skipped,
                    "pass_rate": tr.summary.pass_rate,
                    "duration_ms": tr.duration_ms,
                    "exit_code": tr.exit_code,
                    "parse_mode": tr.parse_mode,
                    "e2e_status": tr.e2e_status,
                }
                test_total += tr.summary.total
                test_passed += tr.summary.passed
                test_failed += tr.summary.failed

            fnd = _load("verify/findings.yaml", FindingsArtifact)
            if fnd is not None:
                items = fnd.findings
                open_items = [f for f in items if f.status == "open"]
                blocking_open = [
                    f for f in open_items if f.severity in ("Blocker", "Critical", "Major")
                ]
                row["findings_summary"] = {
                    "total": len(items),
                    "open": len(open_items),
                    "fixed": sum(1 for f in items if f.status == "fixed"),
                    "verified": sum(1 for f in items if f.status == "verified"),
                    "waived": sum(1 for f in items if f.status == "waived"),
                    "blocking_open": len(blocking_open),
                }
                findings_total += len(items)
                findings_open += len(open_items)
                findings_blocking_open += len(blocking_open)

            repo_rows.append(row)

        writable = [r for r in snapshot.repositories if r.status != "reference"]
        required_int = [
            c
            for c in snapshot.integration
            if any(ac.id == c.ac_id and ac.required for ac in plan.acceptance)
        ]

        return {
            "requirement_id": requirement_id,
            "status": snapshot.status,
            "summary": {
                "repo_total": len(writable),
                "repo_verified": sum(1 for r in writable if r.status == "COMPLETED"),
                "repo_ac_total": repo_ac_total,
                "repo_ac_verified": repo_ac_verified,
                "repo_ac_failed": repo_ac_failed,
                "integration_required_total": len(required_int),
                "integration_required_passed": sum(
                    1 for c in required_int if c.status == "passed"
                ),
                "integration_failed": sum(
                    1 for c in snapshot.integration if c.status == "failed"
                ),
                "test_total": test_total,
                "test_passed": test_passed,
                "test_failed": test_failed,
                "findings_total": findings_total,
                "findings_open": findings_open,
                "findings_blocking_open": findings_blocking_open,
            },
            "repositories": repo_rows,
        }

    async def test_integration(self, requirement_id: str, ac_id: str) -> RequirementStatus:
        snapshot = self.status(requirement_id)
        ac, versions = self._integration_check(snapshot, ac_id)
        if not ac.command.strip():
            raise ValueError(
                f"No automated command was approved for {ac_id}. Submit evidence from the integration environment."
            )
        repositories = self._frozen_repositories(snapshot.requirement)
        timeout = load_config(repositories[ac.repo_ids[0]].path).guardrails.command_timeout_sec
        with tempfile.TemporaryDirectory(prefix="af-integration-") as temp:
            workspace = Path(temp)
            for repo, sha in versions.items():
                export_commit(repositories[repo].path, sha, workspace / "repos" / repo)
            (workspace / "commit-matrix.json").write_text(
                json.dumps(versions, indent=2), encoding="utf-8"
            )
            result = await CommandRunner(timeout_sec=timeout).run_check(
                ac_id, ac.command, workspace
            )
        details = redact_text(f"{ac.command}\n{result.excerpt}").strip()
        self._save_evidence(
            requirement_id,
            EvidenceRecord(
                ac_id=ac_id,
                versions=versions,
                passed=result.passed,
                details=details,
                origin="automatic",
                recorded_at=utc_now_iso(),
            ),
        )
        return self.status(requirement_id)

    def _save_evidence(self, requirement_id: str, evidence: EvidenceRecord) -> None:
        self.store.update(
            requirement_id, lambda record: record.evidence.__setitem__(evidence.ac_id, evidence)
        )
        self._event_log(requirement_id).append(
            "requirement.integration_checked",
            step_key=f"R-Integration:{evidence.ac_id}",
            payload={
                "stage": "stage3",
                "ac_id": evidence.ac_id,
                "passed": evidence.passed,
                "origin": evidence.origin,
                "message": f"{evidence.ac_id} 跨仓联调{'通过' if evidence.passed else '失败'}（{'自动命令' if evidence.origin == 'automatic' else '外部录入'}）",
            },
        )
