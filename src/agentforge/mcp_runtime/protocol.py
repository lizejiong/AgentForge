"""Standard arguments and result schemas for AgentForge MCP tools."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import Field, ValidationError

from agentforge.config.external import DataClassification, ResourceCategory
from agentforge.config.secrets import reject_url_credentials
from agentforge.contracts.external import ApplyReceipt, ChangePlan, ExternalModel, Text, Version

ERROR_CODES = frozenset({
    "ERR_UNAUTHORIZED", "ERR_INVALID_PARAMS", "ERR_NOT_FOUND", "ERR_VERSION_CONFLICT",
    "ERR_STATIC_POLICY_BLOCKED", "ERR_LEASE_CONFLICT", "ERR_IDEMPOTENCY_CONFLICT",
    "ERR_NOT_REVERSIBLE", "ERR_ACL_DENIED", "ERR_UPSTREAM_TIMEOUT", "ERR_INTERNAL",
})


class McpOperationError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        self.code = code if code in ERROR_CODES else "ERR_INTERNAL"
        self.retryable = retryable
        super().__init__(f"{self.code}: {message}")


class ResourceRef(ExternalModel):
    resource_id: Text
    category: ResourceCategory
    environment: Literal["test", "prod"]
    physical_target_key: Text
    params: dict[str, str] = Field(default_factory=dict)


class ResourceArgs(ExternalModel):
    resource_ref: ResourceRef


class SearchArgs(ResourceArgs):
    query: Text
    scope: Text | None = None
    top_k: int = Field(default=5, ge=1, le=20)
    include_deprecated: bool = False


class FetchArgs(ResourceArgs):
    doc_id: Text | None = None
    doc_url: Text | None = None


class InspectArgs(ResourceArgs):
    target_objects: list[Text] | None = Field(default=None, max_length=200)


class TranslateArgs(ResourceArgs):
    text: Text
    target_language: Text
    source_language: Text | None = None


class PlanArgs(ResourceArgs):
    change_spec: dict[str, Any]
    require_snapshot_ref: bool = False


class IdempotentArgs(ResourceArgs):
    idempotency_key: Version


class ApplyArgs(IdempotentArgs):
    plan_id: Version
    mode: Literal["direct_apply", "ticket_submit"]
    expected_version: Version
    ticket_state: Literal["ready", "pending_release"] | None = None
    metadata: dict[str, Any] | None = None


class RollbackArgs(IdempotentArgs):
    snapshot_id: Version
    expected_current_version: Version


class LeaseArgs(ResourceArgs):
    physical_target_key: Text
    owner_id: Text
    ttl_sec: int = Field(ge=1, le=86_400)


class ReleaseLeaseArgs(LeaseArgs):
    lease_token: Version


class PublishArgs(ResourceArgs):
    artifact_key: Text
    title: Text
    markdown_content: str = Field(max_length=512_000)
    expected_pub_version: int = Field(ge=1)
    existing_external_id: Version | None = None
    data_classification: DataClassification
    acl_scope: Text
    metadata: dict[str, Any]


class Ok(ExternalModel):
    ok: Literal[True]


class Document(ExternalModel):
    doc_id: Text
    title: Text
    source_type: ResourceCategory
    doc_status: Literal["published", "draft", "deprecated", "archived"]
    doc_version: Version
    updated_at: datetime
    acl_scope: Text
    external_url: Text
    snippet: str = ""


class SearchResult(Ok):
    items: list[Document] = Field(max_length=20)


class FetchResult(Document, Ok):
    markdown_content: str


class InspectResult(Ok):
    current_version: Version
    observed_at: datetime
    state_summary: dict[str, Any]


class TranslateResult(Ok):
    translated_text: str


class StatusResult(Ok):
    status: Literal["not_found", "in_progress", "applied", "partially_applied", "failed", "unknown"]
    receipt: ApplyReceipt | None = None
    observed_version: Version | None = None


class RollbackResult(Ok):
    rolled_back: Literal[True]
    after_version: Version


class LeaseResult(Ok):
    lease_token: Version
    expires_at: datetime


class PublishResult(Ok):
    external_id: Version
    external_url: Text
    pub_version: int = Field(ge=1)


TOOLS = {
    "af_kb_search": (SearchArgs, SearchResult),
    "af_kb_fetch": (FetchArgs, FetchResult),
    "af_inspect": (InspectArgs, InspectResult),
    "af_translate": (TranslateArgs, TranslateResult),
    "af_plan": (PlanArgs, ChangePlan),
    "af_apply": (ApplyArgs, ApplyReceipt),
    "af_get_apply_status": (IdempotentArgs, StatusResult),
    "af_rollback": (RollbackArgs, RollbackResult),
    "af_acquire_lease": (LeaseArgs, LeaseResult),
    "af_release_lease": (ReleaseLeaseArgs, LeaseResult),
    "af_publish": (PublishArgs, PublishResult),
}


def validate_arguments(tool: str, raw: dict) -> dict:
    try:
        parsed = TOOLS[tool][0].model_validate(raw)
        if isinstance(parsed, FetchArgs):
            if (parsed.doc_id is None) == (parsed.doc_url is None):
                raise ValueError("Supply one document identifier")
            if parsed.doc_url:
                reject_url_credentials(parsed.doc_url)
        if isinstance(parsed, ApplyArgs):
            expected = "test" if parsed.mode == "direct_apply" else "prod"
            if parsed.resource_ref.environment != expected:
                raise ValueError("Invalid operation mode for environment")
        if isinstance(parsed, (LeaseArgs, RollbackArgs)) and parsed.resource_ref.environment != "test":
            raise ValueError("Lease and rollback operations require test")
    except (KeyError, ValidationError, ValueError):
        raise McpOperationError("ERR_INVALID_PARAMS", f"Invalid arguments for {tool}") from None
    return parsed.model_dump(mode="json", exclude_none=True)


def validate_result(tool: str, value: dict) -> dict:
    if value.get("ok") is False:
        raise McpOperationError(
            str(value.get("error_code", "ERR_INTERNAL")),
            str(value.get("message", "Provider rejected the operation"))[:350],
            retryable=value.get("retryable") is True,
        )
    try:
        return TOOLS[tool][1].model_validate(value).model_dump(mode="json", exclude_none=True)
    except ValidationError:
        raise McpOperationError("ERR_INTERNAL", f"Invalid provider result for {tool}") from None
