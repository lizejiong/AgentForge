"""Local console API for business projects and requirement delivery."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from agentforge.config.loader import build_role_resolver
from agentforge.control.controller import diagnose_roles
from agentforge.e2e.models import E2eAcceptanceSnapshot, E2eReportSummaryV1
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.models import (
    BusinessProject,
    DeliveryPlan,
    IntegrationEvidence,
    RequirementRequest,
)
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


class ImportE2eReportRequest(BaseModel):
    report: E2eReportSummaryV1
    repo_id: str | None = None
    purpose: Literal["acceptance", "diagnostic"] = "acceptance"
    origin: Literal["local_run", "imported"] = "imported"
    environment_confirmed: bool = True
    snapshot: E2eAcceptanceSnapshot | None = None
    scope: str = "req"
    base_url: str = ""


class WaiveE2eRequest(BaseModel):
    reason: str


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(422, str(exc)) from exc


def build_requirement_router(controller: RequirementController) -> APIRouter:
    router = APIRouter(prefix="/api")

    @router.get("/business-projects")
    def projects():
        return controller.projects_with_readiness()

    @router.put("/business-projects")
    def save_project(project: BusinessProject):
        with _errors():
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
        auto_start: bool = True,
    ):
        with _errors():
            request = RequirementRequest.model_validate_json(spec)
            sources = [(file.filename or "document", await file.read()) for file in files or []]
            requirement = controller.create(request, sources)
            if auto_start and requirement.entry_mode != "standard" and requirement.approved_at:
                controller.launch(requirement.requirement_id)
            return controller.status(requirement.requirement_id)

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

    @router.post("/requirements/{requirement_id}/analyze")
    async def analyze(requirement_id: str, request: Request):
        with _errors():
            feedback = ""
            images: list[tuple[str, bytes]] = []
            content_type = request.headers.get("content-type", "").lower()
            if "multipart/form-data" in content_type:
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
                    parsed = AnalyzeRequest.model_validate_json(raw_body)
                    feedback = parsed.feedback
            await controller.analyze(requirement_id, feedback=feedback, images=images)
            return controller.status(requirement_id)

    @router.put("/requirements/{requirement_id}/plan")
    def save_plan(requirement_id: str, plan: DeliveryPlan):
        with _errors():
            controller.save_plan(requirement_id, plan)
            return controller.status(requirement_id)

    @router.post("/requirements/{requirement_id}/td")
    async def generate_td(requirement_id: str, request: Request):
        with _errors():
            feedback = ""
            images: list[tuple[str, bytes]] = []
            content_type = request.headers.get("content-type", "").lower()
            if "multipart/form-data" in content_type:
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
                    parsed = AnalyzeRequest.model_validate_json(raw_body)
                    feedback = parsed.feedback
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
    def revise(requirement_id: str, auto_start: bool = True):
        with _errors():
            draft = controller.revise(requirement_id)
            if auto_start and draft.entry_mode != "standard" and draft.approved_at:
                controller.launch(draft.requirement_id)
            return controller.status(draft.requirement_id)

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
    async def integration_feedback(requirement_id: str, request: Request):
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
            return await controller.submit_integration_feedback(
                requirement_id, description=description, logs=logs, images=images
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

    @router.get("/requirements/{requirement_id}/e2e")
    def e2e_overview(requirement_id: str):
        with _errors():
            return controller.e2e_overview(requirement_id)

    @router.get("/requirements/{requirement_id}/e2e/runs/{e2e_run_id}")
    def e2e_run_detail(requirement_id: str, e2e_run_id: str):
        with _errors():
            return controller.get_e2e_run_detail(requirement_id, e2e_run_id)

    @router.post("/requirements/{requirement_id}/e2e/import")
    def import_e2e_report(requirement_id: str, body: ImportE2eReportRequest):
        with _errors():
            return controller.import_e2e_report(
                requirement_id,
                body.report,
                repo_id=body.repo_id,
                purpose=body.purpose,
                origin=body.origin,
                environment_confirmed=body.environment_confirmed,
                snapshot=body.snapshot,
                scope=body.scope,
                base_url=body.base_url,
            )

    @router.post("/requirements/{requirement_id}/e2e/waive")
    def waive_e2e(requirement_id: str, body: WaiveE2eRequest):
        with _errors():
            return controller.waive_e2e(requirement_id, body.reason)

    @router.post("/requirements/{requirement_id}/e2e/waivers/{waiver_id}/revoke")
    def revoke_e2e_waiver(requirement_id: str, waiver_id: str):
        with _errors():
            return controller.revoke_e2e_waiver(requirement_id, waiver_id)

    @router.post("/requirements/{requirement_id}/e2e/snapshot/bump")
    def bump_e2e_snapshot(requirement_id: str):
        with _errors():
            return controller.bump_e2e_snapshot_revision(requirement_id)

    return router
