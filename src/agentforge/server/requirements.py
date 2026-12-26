"""Local console API for business projects and requirement delivery."""

import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from agentforge.config.loader import build_role_resolver
from agentforge.control.controller import diagnose_roles
from agentforge.kernel.store import new_id
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.models import (
    BusinessProject,
    DeliveryPlan,
    IntegrationEvidence,
    RequirementRequest,
)
from agentforge.server._deployment_routes import deployment_errors, register_deployment_routes
from agentforge.server._e2e_routes import register_e2e_routes
from agentforge.server.jobs import JobConflictError, RequirementJobManager
from agentforge.server.runtime import ServerRuntimeConfig
from agentforge.server.sse import stream_run_events


class AnalyzeRequest(BaseModel):
    feedback: str = ""


class SaveTdRequest(BaseModel):
    td_markdown: str = ""


class MergeRepoRequest(BaseModel):
    strategy: Literal["merge", "squash"] = "merge"
    target_branch: str | None = None


class CreateRepoPrRequest(BaseModel):
    title: str | None = None
    base_branch: str | None = None
    draft: bool = False


class ApproveIntegrationRequest(BaseModel):
    note: str = ""


class IntegrationFeedbackRequest(BaseModel):
    description: str
    logs: str = ""


class DispatchIntegrationFixRequest(BaseModel):
    repo_ids: list[str] | None = None
    custom_instructions: dict[str, str] | None = None
    sync: bool = False


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except JobConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(422, str(exc)) from exc


def build_requirement_router(
    controller: RequirementController,
    *,
    jobs: RequirementJobManager | None = None,
    runtime: ServerRuntimeConfig | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api")
    deployment_jobs = jobs or RequirementJobManager()

    register_deployment_routes(router, controller, deployment_jobs, runtime)

    @router.get("/business-projects")
    def projects():
        return controller.projects_with_readiness()

    @router.put("/business-projects")
    def save_project(project: BusinessProject):
        with deployment_errors():
            if runtime is not None:
                for repo in project.repositories:
                    runtime.validate_repo_path_allowed(repo.path)
            return controller.save_project(project)

    @router.post("/business-projects/default")
    def ensure_default_project():
        with _errors():
            project, repo_id = controller.ensure_default_project()
            return {"project": project, "repo_id": repo_id}

    @router.get("/business-projects/{project_id}/roles")
    async def business_project_roles(project_id: str):
        with _errors():
            project = controller.store.get_project(project_id)
            override = project.agent.to_merge_dict() if project.agent is not None else None
            doctor_snap = await controller.workflow.doctor()
            roles = diagnose_roles(None, doctor_snap.adapters, project_agent_override=override)
            resolver = build_role_resolver(None, project_agent_override=override)
            return {
                "project_id": project.project_id,
                "project_name": project.name,
                "agent_override": override,
                "roles": [r.model_dump(mode="json") for r in roles],
                "available_skills": resolver.skill_loader.list_available_skills(),
            }

    @router.get("/requirements")
    def list_requirements():
        with _errors():
            return {"requirements": controller.list_summaries()}

    @router.post("/requirements")
    async def create_requirement(
        spec: Annotated[str, Form()],
        files: Annotated[list[UploadFile] | None, File()] = None,
        requirement_id: Annotated[str | None, Form()] = None,
        auto_start: bool = True,
    ):
        with deployment_errors():
            request = RequirementRequest.model_validate_json(spec)
            sources = [(file.filename or "document", await file.read()) for file in files or []]
            project = controller.store.get_project(request.project_id)
            selected = {candidate.repo_id for candidate in request.candidates}
            managed = any(repo.source_mode == "managed" and (not selected or repo.repo_id in selected)
                          for repo in project.repositories)
            if requirement_id is not None and not re.fullmatch(r"req_[0-9a-f]{16,32}", requirement_id):
                raise ValueError("Invalid preallocated requirement ID")

            async def create():
                requirement = await asyncio.to_thread(controller.create, request, sources, requirement_id=requirement_id)
                if auto_start and requirement.entry_mode != "standard" and requirement.approved_at:
                    controller.launch(requirement.requirement_id)
                return requirement.requirement_id

            if managed:
                if runtime is not None:
                    runtime.validate_repo_path_allowed(controller._managed_root())
                requirement_id = requirement_id or new_id("req")
                try:
                    controller.store.get(requirement_id)
                except KeyError:
                    pass
                else:
                    return controller.status(await create())
                job = deployment_jobs.start(requirement_id, "create", create)
                return JSONResponse(status_code=202, content={"job": job.model_dump(mode="json"), "requirement_id": requirement_id})
            return controller.status(await create())

    @router.get("/requirements/{requirement_id}")
    def status(requirement_id: str):
        with _errors():
            return controller.status(requirement_id)

    @router.get("/requirements/{requirement_id}/acceptance-overview")
    def acceptance_overview(requirement_id: str):
        with _errors():
            return controller.acceptance_overview(requirement_id)

    @router.get("/requirements/{requirement_id}/evidence-attachments/{attachment_id}/raw")
    def evidence_attachment_raw(requirement_id: str, attachment_id: str):
        with _errors():
            data, media_type, _ = controller.get_evidence_attachment_raw(
                requirement_id, attachment_id
            )
            return Response(
                content=data,
                media_type=media_type,
                headers={
                    "Cache-Control": "private, max-age=3600",
                    "X-Content-Type-Options": "nosniff",
                },
            )

    @router.get("/requirements/{requirement_id}/sources/{source_id}/raw")
    def source_raw(requirement_id: str, source_id: str):
        with _errors():
            data, media_type, _ = controller.get_source_raw(requirement_id, source_id)
            return Response(
                content=data,
                media_type=media_type,
                headers={
                    "Cache-Control": "private, max-age=3600",
                    "X-Content-Type-Options": "nosniff",
                },
            )

    @router.get("/requirements/{requirement_id}/events")
    async def requirement_events(
        requirement_id: str,
        request: Request,
        after_seq: int = 0,
        envelope: bool = True,
    ):
        with _errors():
            controller.store.get(requirement_id)
        header_id = request.headers.get("last-event-id")
        cursor = after_seq
        if header_id and header_id.isdigit():
            cursor = max(cursor, int(header_id))
        events_path = controller.event_log_path(requirement_id)
        return StreamingResponse(
            stream_run_events(
                events_path,
                run_id=requirement_id,
                last_event_id=cursor,
                event_name="run.event" if envelope else None,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def _parse_feedback_images(request: Request) -> tuple[str, list[tuple[str, bytes]]]:
        feedback = ""
        images: list[tuple[str, bytes]] = []
        if "multipart/form-data" in request.headers.get("content-type", "").lower():
            form = await request.form()
            try:
                feedback = str(form.get("feedback") or "")
                for key in ("images", "files"):
                    for item in form.getlist(key):
                        if hasattr(item, "read"):
                            images.append((getattr(item, "filename", None) or "screenshot.png", await item.read()))
            finally:
                await form.close()
        else:
            raw_body = await request.body()
            if raw_body.strip():
                feedback = AnalyzeRequest.model_validate_json(raw_body).feedback
        return feedback, images

    @router.get("/requirements/{requirement_id}/jobs")
    def requirement_jobs(requirement_id: str):
        with _errors():
            controller.store.get(requirement_id)
            items = jobs.list_for_requirement(requirement_id) if jobs is not None else []
            return {"jobs": [j.model_dump(mode="json") for j in items]}

    @router.post("/requirements/{requirement_id}/analyze")
    async def analyze(requirement_id: str, request: Request, background: bool = False):
        with _errors():
            feedback, images = await _parse_feedback_images(request)
            if background and jobs is not None:
                record = controller.store.get(requirement_id)
                controller._require_draft(record)
                job = jobs.start(
                    requirement_id,
                    "analyze",
                    lambda: controller.analyze(requirement_id, feedback=feedback, images=images),
                    event_log=controller._event_log(requirement_id),
                )
                return JSONResponse(
                    status_code=202,
                    content={
                        "job": job.model_dump(mode="json"),
                        "status": controller.status(requirement_id).model_dump(mode="json"),
                    },
                )
            await controller.analyze(requirement_id, feedback=feedback, images=images)
            return controller.status(requirement_id)

    @router.put("/requirements/{requirement_id}/plan")
    def save_plan(requirement_id: str, plan: DeliveryPlan):
        with _errors():
            controller.save_plan(requirement_id, plan)
            return controller.status(requirement_id)

    @router.post("/requirements/{requirement_id}/td")
    async def generate_td(requirement_id: str, request: Request, background: bool = False):
        with _errors():
            feedback, images = await _parse_feedback_images(request)
            if background and jobs is not None:
                record = controller.store.get(requirement_id)
                controller._require_draft(record)
                if record.plan is None:
                    raise ValueError("Generate the PRD plan before creating the technical design (TD).")
                job = jobs.start(
                    requirement_id,
                    "td",
                    lambda: controller.generate_td(requirement_id, feedback=feedback, images=images),
                    event_log=controller._event_log(requirement_id),
                )
                return JSONResponse(
                    status_code=202,
                    content={
                        "job": job.model_dump(mode="json"),
                        "status": controller.status(requirement_id).model_dump(mode="json"),
                    },
                )
            await controller.generate_td(requirement_id, feedback=feedback, images=images)
            return controller.status(requirement_id)

    @router.put("/requirements/{requirement_id}/td")
    def save_td(requirement_id: str, body: SaveTdRequest):
        with _errors():
            controller.save_td(requirement_id, body.td_markdown)
            return controller.status(requirement_id)

    @router.post("/requirements/{requirement_id}/approve")
    def approve(requirement_id: str, plan: DeliveryPlan):
        with _errors():
            controller.approve(requirement_id, plan)
            return controller.status(requirement_id)

    @router.post("/requirements/{requirement_id}/revise")
    async def revise(requirement_id: str, auto_start: bool = True):
        with deployment_errors():
            record = controller.store.get(requirement_id)
            next_id = new_id("req")

            async def create_revision():
                draft = await asyncio.to_thread(controller.revise, requirement_id, revised_id=next_id)
                if auto_start and draft.entry_mode != "standard" and draft.approved_at:
                    controller.launch(draft.requirement_id)
                return draft.requirement_id

            if any(repo.source_mode == "managed" for repo in record.candidates):
                if runtime is not None:
                    runtime.validate_repo_path_allowed(controller._managed_root())
                job = deployment_jobs.start(requirement_id, "create", create_revision)
                return JSONResponse(status_code=202, content={"job": job.model_dump(mode="json"), "requirement_id": next_id})
            return controller.status(await create_revision())

    @router.post("/requirements/{requirement_id}/run")
    async def dispatch(requirement_id: str, sync: bool = False):
        with _errors():
            if not controller.store.get(requirement_id).approved_at:
                raise ValueError("Approve the plan before dispatching repository Runs.")
            if sync:
                await controller.advance(requirement_id)
            else:
                controller.launch(requirement_id)
            return controller.status(requirement_id)

    @router.post("/requirements/{requirement_id}/evidence")
    async def evidence(requirement_id: str, request: Request):
        with _errors():
            images: list[tuple[str, bytes]] = []
            content_type = request.headers.get("content-type", "").lower()
            if "multipart/form-data" in content_type:
                form = await request.form()
                try:
                    raw_payload = str(form.get("payload") or "").strip()
                    if not raw_payload:
                        raise ValueError("Missing evidence payload.")
                    body = IntegrationEvidence.model_validate_json(raw_payload)
                    for key in ("images", "files"):
                        for item in form.getlist(key):
                            if hasattr(item, "read"):
                                images.append(
                                    (
                                        getattr(item, "filename", None) or "evidence.png",
                                        await item.read(),
                                    )
                                )
                finally:
                    await form.close()
            else:
                raw_body = await request.body()
                body = IntegrationEvidence.model_validate_json(raw_body)
            return controller.record_evidence(requirement_id, body, images=images)

    @router.post("/requirements/{requirement_id}/checks/{ac_id}")
    async def test(requirement_id: str, ac_id: str):
        with _errors():
            return await controller.test_integration(requirement_id, ac_id)

    @router.post("/requirements/{requirement_id}/integration/approve")
    def approve_integration(
        requirement_id: str, body: ApproveIntegrationRequest | None = None
    ):
        with _errors():
            return controller.approve_integration(
                requirement_id, note=(body.note if body else "")
            )

    @router.post("/requirements/{requirement_id}/integration/feedback")
    async def integration_feedback(
        requirement_id: str, request: Request, background: bool = False, manual: bool = False
    ):
        with _errors():
            description = ""
            logs = ""
            images: list[tuple[str, bytes]] = []
            content_type = request.headers.get("content-type", "").lower()
            if "multipart/form-data" in content_type:
                form = await request.form()
                try:
                    description = str(form.get("description") or "")
                    logs = str(form.get("logs") or "")
                    for key in ("images", "files"):
                        for item in form.getlist(key):
                            if hasattr(item, "read"):
                                images.append(
                                    (
                                        getattr(item, "filename", None) or "integration.png",
                                        await item.read(),
                                    )
                                )
                finally:
                    await form.close()
            else:
                raw_body = await request.body()
                parsed = IntegrationFeedbackRequest.model_validate_json(raw_body)
                description = parsed.description
                logs = parsed.logs
            if background and jobs is not None:
                if not description.strip():
                    raise ValueError("请填写联调发现的问题现象。")
                controller.store.get(requirement_id)
                job = jobs.start(
                    requirement_id,
                    "integration_feedback",
                    lambda: controller.submit_integration_feedback(
                        requirement_id, description=description, logs=logs, images=images, manual=manual
                    ),
                    event_log=controller._event_log(requirement_id),
                )
                return JSONResponse(
                    status_code=202,
                    content={
                        "job": job.model_dump(mode="json"),
                        "status": controller.status(requirement_id).model_dump(mode="json"),
                    },
                )
            return await controller.submit_integration_feedback(
                requirement_id, description=description, logs=logs, images=images, manual=manual
            )

    @router.post("/requirements/{requirement_id}/integration/feedback/{feedback_id}/fix")
    async def dispatch_integration_fix(
        requirement_id: str,
        feedback_id: str,
        body: DispatchIntegrationFixRequest | None = None,
    ):
        with _errors():
            req_body = body or DispatchIntegrationFixRequest()
            return await controller.dispatch_integration_fix(
                requirement_id,
                feedback_id,
                repo_ids=req_body.repo_ids,
                custom_instructions=req_body.custom_instructions,
                sync=req_body.sync,
            )

    @router.post("/requirements/{requirement_id}/integration/feedback/{feedback_id}/dismiss")
    def dismiss_integration_feedback(requirement_id: str, feedback_id: str):
        with _errors():
            return controller.dismiss_integration_feedback(requirement_id, feedback_id)

    @router.post("/requirements/{requirement_id}/repos/{repo_id}/reverify")
    async def reverify_repo(requirement_id: str, repo_id: str, sync: bool = False):
        with _errors():
            return await controller.reverify_repository(requirement_id, repo_id, background=not sync)

    @router.post("/requirements/{requirement_id}/repos/{repo_id}/merge")
    def merge_repo(requirement_id: str, repo_id: str, body: MergeRepoRequest | None = None):
        with _errors():
            req_body = body or MergeRepoRequest()
            return controller.merge_repository(
                requirement_id,
                repo_id,
                strategy=req_body.strategy,
                target_branch=req_body.target_branch,
            )

    @router.post("/requirements/{requirement_id}/repos/{repo_id}/pr")
    def create_repo_pr(requirement_id: str, repo_id: str, body: CreateRepoPrRequest | None = None):
        with _errors():
            req_body = body or CreateRepoPrRequest()
            return controller.create_repository_pr(
                requirement_id,
                repo_id,
                title=req_body.title,
                base_branch=req_body.base_branch,
                draft=req_body.draft,
            )

    register_e2e_routes(router, controller, _errors)

    return router
