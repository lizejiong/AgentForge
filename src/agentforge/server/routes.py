"""FastAPI REST + SSE routes delegating strictly to WorkflowController (TD §8.2)."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from agentforge.config.loader import (
    build_role_resolver,
    load_global_agent_config,
    save_global_agent_config,
)
from agentforge.config.schema import AgentConfig
from agentforge.control.controller import ArtifactPathError, WorkflowController, diagnose_roles
from agentforge.control.models import (
    ClarifySubmission,
    RejectRequest,
    RunRequest,
    WaiveFindingRequest,
)
from agentforge.kernel.lock import RunLockBusyError
from agentforge.server.sse import stream_run_events


class ArtifactUpdateBody(BaseModel):
    content: str


def build_api_router(
    controller: WorkflowController, for_run: Callable[[str], WorkflowController] | None = None
) -> APIRouter:
    router = APIRouter(prefix="/api")

    def _controller_for_run(run_id: str) -> WorkflowController:
        return for_run(run_id) if for_run else controller

    @router.get("/doctor")
    async def get_doctor(project_id: str | None = None):
        try:
            snap = await controller.doctor(project_id=project_id)
            return snap.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/config/roles")
    async def get_global_roles():
        try:
            agent_cfg = load_global_agent_config()
            resolver = build_role_resolver(None)
            doctor_snap = await controller.doctor()
            roles = diagnose_roles(None, doctor_snap.adapters)
            return {
                "agent": agent_cfg.model_dump(mode="json"),
                "roles": [r.model_dump(mode="json") for r in roles],
                "available_skills": resolver.skill_loader.list_available_skills(),
                "adapters": [a.model_dump(mode="json") for a in doctor_snap.adapters],
            }
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.put("/config/roles")
    async def put_global_roles(agent_cfg: AgentConfig):
        try:
            save_global_agent_config(agent_cfg)
            resolver = build_role_resolver(None)
            doctor_snap = await controller.doctor()
            roles = diagnose_roles(None, doctor_snap.adapters)
            return {
                "agent": agent_cfg.model_dump(mode="json"),
                "roles": [r.model_dump(mode="json") for r in roles],
                "available_skills": resolver.skill_loader.list_available_skills(),
            }
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/projects/{project_id}/roles")
    async def get_project_roles(project_id: str):
        try:
            snap = await controller.doctor(project_id=project_id)
            repo_root = controller.resolver.resolve_repo_root(project_id)
            resolver = build_role_resolver(repo_root)
            return {
                "project_id": project_id,
                "roles": [r.model_dump(mode="json") for r in snap.roles],
                "available_skills": resolver.skill_loader.list_available_skills(),
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/projects")
    def get_projects():
        return {"projects": controller.resolver.list_projects()}

    @router.get("/runs")
    def list_runs(project_id: str | None = None):
        snaps = controller.list_runs(project_id=project_id)
        return {"runs": [s.model_dump(mode="json") for s in snaps]}

    @router.post("/runs")
    async def create_run(req: RunRequest, sync: bool = False):
        try:
            run = controller.create_run(req)
        except (KeyError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if sync:
            await controller.execute_run(run.run_id)
        else:
            controller.launch_background(run.run_id)
        return controller.get_status(run.run_id).model_dump(mode="json")

    @router.get("/runs/{run_id}")
    def get_run(run_id: str):
        try:
            return _controller_for_run(run_id).get_status(run_id).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/runs/{run_id}/events")
    async def get_run_events(run_id: str, request: Request, after_seq: int = 0, envelope: bool = False):
        try:
            ctrl = _controller_for_run(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        run = ctrl.store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")

        header_id = request.headers.get("last-event-id")
        cursor = after_seq
        if header_id and header_id.isdigit():
            cursor = max(cursor, int(header_id))

        engine = ctrl._engine_for_run(run)
        events_path = engine.event_log_path(run.run_slug)

        return StreamingResponse(
            stream_run_events(
                events_path, run_id=run_id, last_event_id=cursor, event_name="run.event" if envelope else None
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.post("/runs/{run_id}/clarify")
    async def post_clarify(run_id: str, request: Request, sync: bool = False):
        try:
            images: list[tuple[str, bytes]] = []
            content_type = request.headers.get("content-type", "").lower()
            if "multipart/form-data" in content_type:
                form = await request.form()
                try:
                    body = ClarifySubmission.model_validate_json(str(form.get("payload") or "{}"))
                    for key in ("images", "files"):
                        for item in form.getlist(key):
                            if hasattr(item, "read"):
                                images.append((getattr(item, "filename", None) or "screenshot.png", await item.read()))
                finally:
                    await form.close()
            else:
                body = ClarifySubmission.model_validate_json(await request.body())
            ctrl = _controller_for_run(run_id)
            ctrl.submit_clarify(run_id, body, images=images)
            if sync:
                updated = await ctrl.execute_run(run_id, proceed_from_hitl=True)
                return {"ok": True, "run_id": run_id, "status": updated.status}
            ctrl.launch_background(run_id, proceed_from_hitl=True)
            return {"ok": True, "run_id": run_id, "status": "RUNNING"}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/runs/{run_id}/artifacts/{rel_path:path}")
    def get_artifact(run_id: str, rel_path: str):
        try:
            return _controller_for_run(run_id).get_artifact(run_id, rel_path).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ArtifactPathError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.put("/runs/{run_id}/artifacts/{rel_path:path}")
    def put_artifact(run_id: str, rel_path: str, body: ArtifactUpdateBody):
        try:
            return _controller_for_run(run_id).put_artifact(run_id, rel_path, body.content).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ArtifactPathError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @router.get("/runs/{run_id}/diff")
    def get_diff(run_id: str, include_run_artifacts: bool = True):
        try:
            return _controller_for_run(run_id).get_diff(run_id, include_run_artifacts=include_run_artifacts).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/runs/{run_id}/questions")
    def get_questions(run_id: str):
        import yaml

        from agentforge.contracts.spec import QuestionsArtifact

        try:
            art = _controller_for_run(run_id).get_artifact(run_id, "spec/questions.yaml")
            parsed = QuestionsArtifact.model_validate(yaml.safe_load(art.content))
            return parsed.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FileNotFoundError:
            return {"questions": []}

    @router.get("/runs/{run_id}/tasks")
    def get_tasks_dag(run_id: str):
        import yaml

        from agentforge.contracts.impl import TaskDAGArtifact

        try:
            art = _controller_for_run(run_id).get_artifact(run_id, "impl/tasks.yaml")
            parsed = TaskDAGArtifact.model_validate(yaml.safe_load(art.content))
            return parsed.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FileNotFoundError:
            return {"summary": "", "acceptance_criteria": [], "tasks": []}

    @router.get("/runs/{run_id}/findings")
    def get_findings(run_id: str):
        import yaml

        from agentforge.contracts.verify import FindingsArtifact

        try:
            art = _controller_for_run(run_id).get_artifact(run_id, "verify/findings.yaml")
            parsed = FindingsArtifact.model_validate(yaml.safe_load(art.content))
            return parsed.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FileNotFoundError:
            return {"summary": "", "findings": []}

    @router.get("/runs/{run_id}/verification")
    def get_verification(run_id: str):
        import yaml

        from agentforge.contracts.verify import (
            AcceptanceReportArtifact,
            FindingsArtifact,
            TestReportArtifact,
            VerificationRulesArtifact,
        )

        try:
            ctrl = _controller_for_run(run_id)
            # Ensure run exists
            ctrl.get_status(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        def _load_yaml(rel_path: str, model_cls):
            try:
                art = ctrl.get_artifact(run_id, rel_path)
                raw = yaml.safe_load(art.content)
                if not raw:
                    return None
                return model_cls.model_validate(raw).model_dump(mode="json")
            except (FileNotFoundError, ValueError):
                return None

        return {
            "run_id": run_id,
            "acceptance": _load_yaml("verify/acceptance-report.yaml", AcceptanceReportArtifact),
            "test_report": _load_yaml("verify/test-report.yaml", TestReportArtifact),
            "findings": _load_yaml("verify/findings.yaml", FindingsArtifact),
            "rules": _load_yaml("verify/verification-rules.yaml", VerificationRulesArtifact),
        }

    @router.post("/runs/{run_id}/findings/{fnd_id}/waive")
    def waive_finding(run_id: str, fnd_id: str, body: WaiveFindingRequest):
        try:
            res = _controller_for_run(run_id).waive_finding(run_id, fnd_id, body.waiver_reason)
            if not res.ok:
                raise HTTPException(status_code=400, detail=res.message)
            return res.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/runs/{run_id}/approve")
    async def post_approve(run_id: str, sync: bool = False):
        try:
            res = await _controller_for_run(run_id).approve(run_id, background=not sync)
            if not res.ok:
                raise HTTPException(status_code=422, detail={"message": res.message, "validation_errors": res.validation_errors})
            return res.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RunLockBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/runs/{run_id}/reject")
    async def post_reject(run_id: str, request: Request, sync: bool = False):
        try:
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
                    feedback = RejectRequest.model_validate_json(raw_body).feedback
            res = await _controller_for_run(run_id).reject(
                run_id, feedback, background=not sync, images=images
            )
            if not res.ok:
                raise HTTPException(status_code=400, detail=res.message)
            return res.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RunLockBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/runs/{run_id}/resume")
    async def post_resume(run_id: str, sync: bool = False):
        try:
            res = await _controller_for_run(run_id).resume(run_id, background=not sync)
            return res.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RunLockBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/runs/{run_id}/reverify")
    async def post_reverify(run_id: str, sync: bool = False):
        try:
            res = await _controller_for_run(run_id).reverify_run(run_id, background=not sync)
            if not res.ok:
                raise HTTPException(status_code=400, detail=res.message)
            return res.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RunLockBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/runs/{run_id}/cancel")
    async def post_cancel(run_id: str):
        try:
            res = await _controller_for_run(run_id).request_cancel(run_id)
            return res.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return router
