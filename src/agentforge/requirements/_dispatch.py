"""Child Run dispatch, dependency scheduling, and repository specs."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager

from agentforge.control.controller import WorkflowController
from agentforge.control.models import FrozenRunSpec, RunRequest
from agentforge.kernel import file_lock
from agentforge.kernel.lock import RunLockBusyError
from agentforge.kernel.storage import require_storage
from agentforge.requirements.models import (
    DeliveryPlan,
    Repository,
    RepositoryProgress,
    RequirementRecord,
)
from agentforge.requirements.plan import (
    repository_acceptance,
)
from agentforge.requirements.prd import (
    render_repo_context,
    render_repo_prd,
)


class RequirementDispatchMixin:
    def _controller(self, repo: Repository) -> WorkflowController:
        self.validate_frozen_checkout(repo)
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
                file_lock.acquire(handle.fileno())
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
                require_storage(self.store.root)
                require_storage(repositories[scope.repo_id].path)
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
                run = await asyncio.to_thread(ctrl.create_run, run_req, frozen=spec)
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
            build=record.builds.get(repo_id),
            entry_mode=record.entry_mode,  # type: ignore[arg-type]
            branch_start_sha=approved_repo.target_commit_sha if record.entry_mode == "verify" else None,
            submitted_commit_sha=approved_repo.target_commit_sha if record.entry_mode == "verify" else None,
            reference_paths=reference_paths,
            image_paths=image_paths,
            project_agent_override=self._project_agent_override(record.project_id),
            external_resources=self.store.get_project(record.project_id).external_resources,
            external_hub_root=str(self.store.root),
            external_req_ids=[item.id for item in plan.requirements if repo_id in item.repo_ids],
            external_ac_ids=[item.id for item in plan.acceptance if repo_id in item.repo_ids],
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
            build=record.builds.get(repo_id),
            prd=prd,
            td=record.td_markdown,
            context=context,
            provenance=json.dumps(provenance, ensure_ascii=False, indent=2) + "\n",
            required_acs=[ac.id for ac in local if ac.required],
            optional_acs=[ac.id for ac in local if not ac.required],
            reference_paths=reference_paths,
            image_paths=image_paths,
            project_agent_override=self._project_agent_override(record.project_id),
            external_resources=self.store.get_project(record.project_id).external_resources,
            external_hub_root=str(self.store.root),
            external_req_ids=[item.id for item in plan.requirements if repo_id in item.repo_ids],
            external_ac_ids=[item.id for item in plan.acceptance if repo_id in item.repo_ids],
        )
