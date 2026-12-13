"""Project registration, requirement creation, and source management."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from agentforge.config.loader import (
    inspect_repo_commands,
    resolve_org_config_path,
)
from agentforge.kernel.git_manager import GitError, GitManager
from agentforge.kernel.store import new_id, utc_now_iso
from agentforge.requirements.models import (
    AcceptanceItem,
    BusinessProject,
    Candidate,
    CandidateRequest,
    DeliveryPlan,
    PlannedRepository,
    Repository,
    RequirementItem,
    RequirementRecord,
    RequirementRequest,
)
from agentforge.requirements.sources import image_filename, read_source
from agentforge.requirements.workspace import (
    repository_root,
)


class RequirementCatalogMixin:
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
