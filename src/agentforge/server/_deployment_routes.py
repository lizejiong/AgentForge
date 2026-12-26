"""Managed repository and deployment operation HTTP surface."""
from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from agentforge.config.build_profile import BuildProfile
from agentforge.config.toolchains import inventory
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.remote_git import RepositoryBusyError, branch_ref
from agentforge.kernel.storage import LowStorageError, storage_status
from agentforge.requirements._builds import latest_revision, suggested_profile
from agentforge.requirements._managed_repos import ManagedRepoRequest, RepositoryConflict
from agentforge.requirements._preflight import check_profile, delivery_check
from agentforge.requirements._verify_range import preview_range
from agentforge.requirements.controller import RequirementController
from agentforge.server.auth import resolve_actor
from agentforge.server.jobs import JobConflictError, RequirementJobManager
from agentforge.server.runtime import ServerRuntimeConfig


class ProfileChange(BaseModel):
    profile: BuildProfile | None
    previous: BuildProfile | None
    commit: str


class FetchManagedRequest(BaseModel):
    branch: str | None = None


class CleanupManagedRequest(BaseModel):
    identity: str


class WithdrawManagedRequest(BaseModel):
    managed_repo_id: str


class VerifyPreviewRequest(BaseModel):
    base_ref: str
    target_ref: str


@contextmanager
def deployment_errors() -> Iterator[None]:
    try:
        yield
    except KeyError as exc:
        raise HTTPException(404, redact_text(str(exc))) from exc
    except (RepositoryConflict, RepositoryBusyError, JobConflictError) as exc:
        raise HTTPException(409, redact_text(str(exc))) from exc
    except LowStorageError as exc:
        raise HTTPException(507, redact_text(str(exc))) from exc
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(422, redact_text(str(exc))) from exc


def register_deployment_routes(
    router: APIRouter, controller: RequirementController, jobs: RequirementJobManager,
    runtime: ServerRuntimeConfig | None,
) -> None:
    def check_root():
        root = controller._managed_root()
        if runtime is not None:
            runtime.validate_repo_path_allowed(root)
        return root

    @router.get("/deployment/operations/{job_id}")
    def deployment_operation(job_id: str):
        job = jobs.get(job_id)
        if job is None or job.kind not in {"clone", "fetch", "create"}:
            raise HTTPException(404, "Operation no longer available; inspect the repository or requirement")
        return job

    @router.get("/deployment/storage")
    def deployment_storage():
        with deployment_errors():
            root = check_root() if os.environ.get("AGENTFORGE_REPO_ROOT") else controller.workflow.default_repo_root
            return {"hub": storage_status(controller.store.root),
                    "repositories": storage_status(root)}

    @router.get("/business-projects/{project_id}/managed-repositories")
    def managed_repositories(project_id: str):
        with deployment_errors():
            return {"repositories": controller.managed_repositories(project_id)}

    @router.post("/business-projects/{project_id}/managed-repositories", status_code=202)
    async def clone_managed(project_id: str, body: ManagedRepoRequest, request: Request):
        with deployment_errors():
            check_root()
            actor = resolve_actor(request)
            # Persist the identity before acknowledging the asynchronous operation.
            item = await asyncio.to_thread(controller.reserve_managed, project_id, body, actor)
            resource = f"{project_id}:{body.repo_id}"
            existing = jobs.running_job(resource, "clone")
            if existing is not None:
                return {"job": existing, "managed_repo_id": item.managed_repo_id}
            job = jobs.start(resource, "clone",
                             lambda: asyncio.to_thread(controller.clone_reserved, item, actor))
            return {"job": job, "managed_repo_id": item.managed_repo_id}

    @router.post("/business-projects/{project_id}/managed-repositories/{repo_id}/fetch", status_code=202)
    async def fetch_managed(project_id: str, repo_id: str, body: FetchManagedRequest, request: Request):
        with deployment_errors():
            check_root()
            item = controller._managed(project_id, repo_id)
            if item.status != "ready":
                raise RepositoryConflict("Managed repository is not ready")
            branch = branch_ref(body.branch or item.branch)
            actor = resolve_actor(request)
            job = jobs.start(f"{project_id}:{repo_id}", "fetch",
                             lambda: asyncio.to_thread(controller.fetch_managed, project_id, repo_id, branch, actor))
            return {"job": job, "managed_repo_id": item.managed_repo_id}

    @router.get("/business-projects/{project_id}/managed-repositories/{repo_id}/branches")
    def managed_branches(project_id: str, repo_id: str):
        with deployment_errors():
            check_root()
            branches = controller.list_managed_branches(project_id, repo_id)
            return {"branches": branches, "last_fetch_at": controller._managed(project_id, repo_id).last_fetch_at}

    @router.post("/business-projects/{project_id}/managed-repositories/{repo_id}/cleanup")
    def cleanup_managed(project_id: str, repo_id: str, body: CleanupManagedRequest, request: Request):
        with deployment_errors():
            check_root()
            return controller.cleanup_managed(project_id, repo_id, body.identity, resolve_actor(request))

    @router.post("/business-projects/{project_id}/managed-repositories/{repo_id}/withdraw")
    def withdraw_failed_clone(project_id: str, repo_id: str, body: WithdrawManagedRequest, request: Request):
        with deployment_errors():
            check_root()
            if jobs.is_running(f"{project_id}:{repo_id}", "clone"):
                raise RepositoryConflict("克隆任务尚未结束。")
            controller.withdraw_failed_clone(project_id, repo_id, body.managed_repo_id, resolve_actor(request))
            return {"withdrawn": True}

    @router.post("/business-projects/{project_id}/repositories/{repo_id}/verify-preview")
    def verify_preview(project_id: str, repo_id: str, body: VerifyPreviewRequest):
        with deployment_errors():
            repo = controller._repositories(project_id)[repo_id]
            if runtime is not None:
                runtime.validate_repo_path_allowed(repo.path)
            return preview_range(controller, project_id, repo, body.base_ref.strip(), body.target_ref.strip())

    profile_path = "/business-projects/{project_id}/repositories/{repo_id}/build-profile"

    def registered(project_id, repo_id):
        repo = controller._repositories(project_id)[repo_id]
        if runtime:
            runtime.validate_repo_path_allowed(repo.path)
        controller.validate_managed_binding(project_id, repo)
        return repo

    @router.get(profile_path)
    def get_build_profile(project_id: str, repo_id: str):
        with deployment_errors():
            repo = registered(project_id, repo_id)
            sha = latest_revision(repo)
            return {"inventory": inventory(), "commit": sha, "manual": repo.build_profile is not None,
                    "profile": repo.build_profile or suggested_profile(repo, sha),
                    "delivery": delivery_check(repo.remote)}

    @router.post(profile_path)
    def check_build_profile(project_id: str, repo_id: str, profile: BuildProfile):
        with deployment_errors():
            repo = registered(project_id, repo_id)
            return check_profile(repo, profile)

    @router.put(profile_path)
    def save_build_profile(project_id: str, repo_id: str, change: ProfileChange):
        with deployment_errors():
            repo = registered(project_id, repo_id)
            result = check_profile(repo, change.profile) if change.profile else {}
            with controller._project_lock(project_id):
                current = registered(project_id, repo_id)
                if (current != repo or latest_revision(current) != change.commit
                        or current.build_profile != change.previous):
                    raise RepositoryConflict("仓库或配置已变化，请重新打开构建环境。")
                project = controller.store.get_project(project_id)
                for item in project.repositories:
                    if item.repo_id == repo_id:
                        item.build_profile = change.profile
                controller._save_project_locked(project)
            return result
