"""Local console actions for external resource bindings, gates and publishing."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from agentforge.config.external import ProjectExternalGovernanceConfig
from agentforge.config.loader import load_global_agent_config, resolve_org_config_path
from agentforge.config.secrets import reject_secret_literal
from agentforge.contracts.external import ExternalDocRefInput
from agentforge.mcp_runtime.client import McpClient
from agentforge.requirements.controller import RequirementController
from agentforge.server.auth import resolve_actor
from agentforge.server.requirements import _errors


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ExternalAction(RequestModel):
    approval_digest: str = Field(default="", max_length=64)
    feedback: str = Field(default="", max_length=8000)
    ephemeral_secrets: dict[str, dict[str, SecretStr]] = Field(default_factory=dict, max_length=32)

    def secrets(self) -> dict[str, dict[str, str]]:
        return {res: {key: value.get_secret_value() for key, value in vars_.items()} for res, vars_ in self.ephemeral_secrets.items()}


class ProductionSubmit(ExternalAction):
    plan_id: str


class ClarificationConfirmation(RequestModel):
    decision: str = Field(min_length=1, max_length=8000)
    evidence_refs: list[str] = Field(default_factory=list, max_length=30)


class ReferenceEdit(RequestModel):
    external_doc_refs: list[ExternalDocRefInput] = Field(max_length=12)


class Disposition(RequestModel):
    disposition: Literal["keep", "cancel_requested", "incremental_needed"]


def build_external_router(controller: RequirementController) -> APIRouter:
    router = APIRouter(prefix="/api")

    @router.get("/external/providers")
    def providers():
        with _errors():
            return {
                name: {
                    "categories": provider.categories, "transport": provider.transport,
                    "operations": {tool: spec.kind for tool, spec in provider.operations.items()},
                    "supports_lease": provider.supports_lease,
                    "credential_inputs": {
                        scope: binding.env_vars for scope, binding in provider.credentials.items()
                        if binding.allow_ephemeral_prompt
                    },
                }
                for name, provider in load_global_agent_config().mcps.items()
            }

    @router.get("/projects/{project_id}/external-resources")
    def project_resources(project_id: str):
        with _errors():
            return controller.store.get_project(project_id).external_resources

    @router.put("/projects/{project_id}/external-resources")
    def save_resources(project_id: str, body: ProjectExternalGovernanceConfig):
        with _errors():
            project = controller.store.get_project(project_id)
            body.validate_bindings(load_global_agent_config().mcps)
            controller.store.save_project(project.model_copy(update={"external_resources": body}))
            return body

    @router.post("/projects/{project_id}/external-resources/{resource_id}/probe")
    async def probe(project_id: str, resource_id: str):
        with _errors():
            project = controller.store.get_project(project_id)
            resource = project.external_resources.resources[resource_id]
            config = load_global_agent_config()
            project.external_resources.validate_bindings(config.mcps)
            path = resolve_org_config_path()
            client = McpClient(config.mcps, cwd=path.parent if path else None)
            allowed = resource.tools(config.mcps[resource.provider_id])
            if "af_inspect" in allowed:
                result = await client.call(resource, "af_inspect", {})
                return {"ok": True, "current_version": result["current_version"]}
            if "af_kb_search" in allowed:
                await client.call(resource, "af_kb_search", {"query": "AgentForge connectivity probe", "top_k": 1}, agent=True)
                return {"ok": True}
            if "af_translate" in allowed:
                await client.call(resource, "af_translate", {"text": "AgentForge", "target_language": "en"}, agent=True)
                return {"ok": True}
            raise ValueError("Resource has no authorized connectivity probe")

    @router.put("/requirements/{requirement_id}/external-references")
    def update_references(requirement_id: str, body: ReferenceEdit):
        with _errors():
            def update(record):
                controller._require_draft(record)
                for ref in body.external_doc_refs:
                    reject_secret_literal(ref.doc_url or ref.doc_id or "", "external reference")
                record.external_doc_refs = body.external_doc_refs

            controller.store.update(requirement_id, update)
            return controller.status(requirement_id)

    @router.post("/requirements/{requirement_id}/clarifications/{clarification_id}/confirm")
    def confirm(requirement_id: str, clarification_id: str, body: ClarificationConfirmation, request: Request):
        with _errors():
            controller.confirm_clarification(
                requirement_id, clarification_id, body.decision, resolve_actor(request), body.evidence_refs
            )
            return controller.status(requirement_id)

    @router.get("/runs/{run_id}/external-changes")
    def run_changes(run_id: str):
        with _errors():
            return controller.for_run(run_id).external_state(run_id)

    @router.post("/runs/{run_id}/external-changes/{action}")
    async def decide(run_id: str, action: Literal["approve", "reject", "retry"], body: ExternalAction, request: Request):
        with _errors():
            return await controller.for_run(run_id).decide_external(
                run_id, action=action, actor=resolve_actor(request), digest=body.approval_digest,
                feedback=body.feedback, credentials=body.secrets(), background=True,
            )

    @router.get("/requirements/{requirement_id}/prod-changes")
    async def prod_status(requirement_id: str):
        with _errors():
            return await controller.production_status(requirement_id)

    @router.post("/requirements/{requirement_id}/prod-changes/plan")
    async def plan_prod(requirement_id: str, body: ExternalAction):
        with _errors():
            return await controller.preview_production(requirement_id, body.secrets())

    @router.post("/requirements/{requirement_id}/prod-changes/submit")
    async def submit_prod(requirement_id: str, body: ProductionSubmit, request: Request):
        with _errors():
            return await controller.submit_production(
                requirement_id, body.plan_id, body.approval_digest, resolve_actor(request), body.secrets(),
            )

    @router.post("/requirements/{requirement_id}/prod-changes/{plan_id}/disposition")
    def dispose(requirement_id: str, plan_id: str, body: Disposition, request: Request):
        with _errors():
            controller.dispose_production_ticket(
                requirement_id, plan_id, body.disposition, resolve_actor(request)
            )
            return {"ok": True}

    @router.get("/requirements/{requirement_id}/publications")
    def publications(requirement_id: str):
        with _errors():
            return controller.publication_rows(requirement_id)

    @router.post("/requirements/{requirement_id}/publications/{pub_id}/retry")
    async def retry(requirement_id: str, pub_id: str):
        with _errors():
            return await controller.retry_publication(requirement_id, pub_id)

    return router
