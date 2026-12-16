"""FastAPI routes and request schemas for requirement E2E acceptance."""

from __future__ import annotations

import shlex
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Literal

from fastapi import APIRouter
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agentforge.e2e.models import E2eReportSummaryV1
from agentforge.requirements.controller import RequirementController


class ImportE2eReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    report: E2eReportSummaryV1
    purpose: Literal["acceptance", "diagnostic"] = "acceptance"
    environment_confirmed: bool = False


class WaiveE2eRequest(BaseModel):
    reason: str


class RunE2eRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purpose: Literal["acceptance", "diagnostic"] = "acceptance"
    scope: Literal["req", "p0", "all"] = "req"
    base_url: str = Field(min_length=1)
    environment_confirmed: bool = False
    frontend_service_mode: Literal["external", "managed"] | None = None
    dev_server_command: list[str] | str | None = None
    dev_server_env: dict[str, str] = Field(default_factory=dict)
    dev_server_ready_url: str | None = None
    dev_server_ready_timeout_sec: float = Field(default=30.0, gt=0)
    case_ids: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    grep: str = ""
    timeout_sec: float = Field(default=600.0, gt=0)
    env_overrides: dict[str, str] = Field(default_factory=dict)
    nodes_module: str | None = None
    parent_run_id: str | None = None
    sync: bool = False

    @field_validator("dev_server_command")
    @classmethod
    def _normalize_dev_server_command(cls, v: list[str] | str | None) -> list[str] | None:
        if v is None:
            return None
        if isinstance(v, str):
            tokens = shlex.split(v)
            if not tokens:
                raise ValueError("dev_server_command cannot be blank")
            return tokens
        cleaned = [part.strip() for part in v if part.strip()]
        if not cleaned:
            raise ValueError("dev_server_command cannot be empty")
        return cleaned

    @model_validator(mode="after")
    def _validate_managed_mode(self) -> "RunE2eRequest":
        if self.frontend_service_mode == "managed" and not self.dev_server_command:
            raise ValueError("frontend_service_mode='managed' requires dev_server_command")
        return self


class E2eFeedbackRequest(BaseModel):
    note: str = ""


def register_e2e_routes(
    router: APIRouter,
    controller: RequirementController,
    errors_ctx: Callable[[], AbstractContextManager[None]],
) -> None:
    @router.get("/requirements/{requirement_id}/e2e")
    def e2e_overview(requirement_id: str):
        with errors_ctx():
            return controller.e2e_overview(requirement_id)

    @router.get("/requirements/{requirement_id}/e2e/runs/{e2e_run_id}")
    def e2e_run_detail(requirement_id: str, e2e_run_id: str):
        with errors_ctx():
            return controller.get_e2e_run_detail(requirement_id, e2e_run_id)

    @router.post("/requirements/{requirement_id}/e2e/import")
    def import_e2e_report(requirement_id: str, body: ImportE2eReportRequest):
        with errors_ctx():
            return controller.import_e2e_report(
                requirement_id,
                body.report,
                purpose=body.purpose,
                environment_confirmed=body.environment_confirmed,
            )

    @router.post("/requirements/{requirement_id}/e2e/runs/{e2e_run_id}/confirm-environment")
    def confirm_e2e_run_environment(requirement_id: str, e2e_run_id: str):
        with errors_ctx():
            return controller.confirm_e2e_run_environment(requirement_id, e2e_run_id)

    @router.post("/requirements/{requirement_id}/e2e/waive")
    def waive_e2e(requirement_id: str, body: WaiveE2eRequest):
        with errors_ctx():
            return controller.waive_e2e(requirement_id, body.reason)

    @router.post("/requirements/{requirement_id}/e2e/waivers/{waiver_id}/revoke")
    def revoke_e2e_waiver(requirement_id: str, waiver_id: str):
        with errors_ctx():
            return controller.revoke_e2e_waiver(requirement_id, waiver_id)

    @router.post("/requirements/{requirement_id}/e2e/run")
    async def run_e2e(requirement_id: str, body: RunE2eRequest):
        with errors_ctx():
            e2e_run_id, summary, req_status = await controller.run_e2e(
                requirement_id,
                base_url=body.base_url,
                purpose=body.purpose,
                scope=body.scope,
                environment_confirmed=body.environment_confirmed,
                frontend_service_mode=body.frontend_service_mode,
                dev_server_command=body.dev_server_command,
                dev_server_env=body.dev_server_env,
                dev_server_ready_url=body.dev_server_ready_url,
                dev_server_ready_timeout_sec=body.dev_server_ready_timeout_sec,
                case_ids=body.case_ids,
                tags=body.tags,
                grep=body.grep,
                timeout_sec=body.timeout_sec,
                env_overrides=body.env_overrides,
                nodes_module=body.nodes_module,
                parent_run_id=body.parent_run_id,
                sync=body.sync,
            )
            return {
                "e2e_run_id": e2e_run_id,
                "run": summary.model_dump(mode="json") if summary is not None else None,
                "status": req_status.model_dump(mode="json"),
            }

    @router.post("/requirements/{requirement_id}/e2e/runs/{e2e_run_id}/cancel")
    async def cancel_e2e_run(requirement_id: str, e2e_run_id: str):
        with errors_ctx():
            return await controller.cancel_e2e_run(requirement_id, e2e_run_id)

    @router.get("/requirements/{requirement_id}/e2e/runs/{e2e_run_id}/artifacts/{artifact_path:path}")
    def e2e_artifact_raw(requirement_id: str, e2e_run_id: str, artifact_path: str):
        with errors_ctx():
            target, media_type, filename = controller.resolve_e2e_artifact_path(
                requirement_id, e2e_run_id, artifact_path
            )
            headers = {
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            }
            base_mime = media_type.split(";", 1)[0].strip().lower()
            if base_mime in {"text/html", "application/xhtml+xml"}:
                headers["Content-Security-Policy"] = (
                    "sandbox allow-scripts; default-src 'self' 'unsafe-inline' data: blob:"
                )
            elif base_mime == "image/svg+xml":
                headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
                headers["Content-Disposition"] = f'attachment; filename="{filename}"'
            return FileResponse(
                path=target,
                media_type=media_type,
                headers=headers,
            )

    @router.post("/requirements/{requirement_id}/e2e/runs/{e2e_run_id}/feedback")
    async def submit_e2e_feedback(
        requirement_id: str,
        e2e_run_id: str,
        body: E2eFeedbackRequest | None = None,
    ):
        with errors_ctx():
            return await controller.submit_e2e_failure_feedback(
                requirement_id,
                e2e_run_id,
                note=(body.note if body else ""),
            )

    @router.post("/requirements/{requirement_id}/e2e/snapshot/bump")
    def bump_e2e_snapshot(requirement_id: str):
        with errors_ctx():
            return controller.bump_e2e_snapshot_revision(requirement_id)

