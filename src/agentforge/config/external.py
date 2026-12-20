"""Organization-owned providers and project-owned external resource bindings."""

from __future__ import annotations

import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from agentforge.config.secrets import (
    reject_secret_literal,
    reject_sensitive_kv,
    reject_url_credentials,
    sensitive_name,
    validate_env_var_name,
)

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
OperationKind = Literal["read", "stateless", "mutation"]
CredentialScope = Literal["read", "test_apply", "prod_ticket", "publish"]
ResourceCategory = Literal[
    "knowledge_base", "wiki", "rag", "git_docs", "database", "config_center", "iam", "i18n",
    "ticket_platform",
]
ProdTicketTrigger = Literal["on_pr_merged", "on_pr_opened"]
DataClassification = Literal["public", "internal", "restricted"]

KNOWLEDGE_CATEGORIES = frozenset({"knowledge_base", "wiki", "rag", "git_docs"})
PUBLISH_CATEGORIES = frozenset({"wiki", "rag", "git_docs"})
TOOL_KINDS: dict[str, OperationKind] = {
    "af_kb_search": "read",
    "af_kb_fetch": "read",
    "af_inspect": "read",
    "af_translate": "stateless",
    "af_plan": "mutation",
    "af_apply": "mutation",
    "af_get_apply_status": "read",
    "af_rollback": "mutation",
    "af_acquire_lease": "mutation",
    "af_release_lease": "mutation",
    "af_publish": "mutation",
}
AGENT_TOOLS = frozenset({"af_kb_search", "af_kb_fetch", "af_inspect", "af_translate"})
HEADER_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ExternalConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class McpOperationSpec(ExternalConfigModel):
    kind: OperationKind
    timeout_sec: int | None = Field(default=None, ge=1, le=300)
    max_calls_per_step: int | None = Field(default=None, ge=1, le=100)
    redact_fields: list[str] = Field(default_factory=list)


class CredentialBindingRef(ExternalConfigModel):
    env_vars: list[str] = Field(default_factory=list)
    http_headers: dict[str, str] = Field(default_factory=dict)
    allow_ephemeral_prompt: bool = False

    @model_validator(mode="after")
    def _references_only(self) -> CredentialBindingRef:
        for name in self.env_vars:
            validate_env_var_name(name)
        for name, template in self.http_headers.items():
            refs = HEADER_REF.findall(template)
            prefix = HEADER_REF.sub("", template).strip()
            if (
                not re.fullmatch(r"[A-Za-z0-9-]+", name)
                or len(refs) != 1
                or not set(refs) <= set(self.env_vars)
                or prefix.lower() not in {"", "bearer", "basic"}
                or "\n" in template
                or "\r" in template
            ):
                raise ValueError("HTTP headers must reference a declared runtime variable")
        return self


class McpProviderConfig(ExternalConfigModel):
    transport: Literal["stdio", "http"] = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None
    categories: list[ResourceCategory] = Field(min_length=1)
    operations: dict[Identifier, McpOperationSpec] = Field(min_length=1)
    credentials: dict[CredentialScope, CredentialBindingRef] = Field(default_factory=dict)
    default_timeout_sec: int = Field(default=15, ge=1, le=300)
    max_response_bytes: int = Field(default=65_536, ge=1024, le=512_000)
    kb_stale_days: int = Field(default=180, ge=7, le=3650)
    supports_lease: bool = False

    @model_validator(mode="after")
    def _validate_provider(self) -> McpProviderConfig:
        if self.transport == "stdio":
            if not self.command or self.url or any(b.http_headers for b in self.credentials.values()):
                raise ValueError("stdio requires a command and environment credential references")
            for arg in [self.command, *self.args]:
                reject_secret_literal(arg, "provider command")
                if arg.startswith("-") and sensitive_name(arg.split("=", 1)[0]):
                    raise ValueError("Provider command arguments cannot carry credentials")
        else:
            url = urlsplit(reject_url_credentials(self.url or ""))
            if self.command or self.args or url.scheme not in {"http", "https"} or not url.hostname or url.fragment:
                raise ValueError("HTTP providers require a Streamable HTTP URL")
        for tool, spec in self.operations.items():
            if TOOL_KINDS.get(tool) != spec.kind:
                raise ValueError(f"Invalid standard MCP operation or kind for {tool}")
        if self.credentials.get("read", CredentialBindingRef()).allow_ephemeral_prompt:
            raise ValueError("Interactive credentials are reserved for kernel operations")
        read = {n.upper() for n in self.credentials.get("read", CredentialBindingRef()).env_vars}
        privileged = {
            n.upper()
            for scope, binding in self.credentials.items()
            if scope != "read"
            for n in binding.env_vars
        }
        if read & privileged:
            raise ValueError("Read and privileged credential references must be separate")
        if self.supports_lease and not {"af_acquire_lease", "af_release_lease"} <= self.operations.keys():
            raise ValueError("A lease-enabled provider must implement both lease operations")
        return self


class EnvTargetBinding(ExternalConfigModel):
    physical_target_key: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
    params: dict[str, str] = Field(default_factory=dict)
    approval_policy: Literal["hitl", "auto_low_risk"] = "hitl"
    isolation_mode: Literal["isolated", "shared_lease"] = "isolated"

    _check_target = field_validator("physical_target_key")(reject_secret_literal)
    _check_params = field_validator("params")(reject_sensitive_kv)


class PublicationPolicyConfig(ExternalConfigModel):
    enabled: bool = False
    data_classification: DataClassification = "internal"
    destination_acl: str = ""
    allow_full_td: bool = False
    allow_external_change_details: bool = False
    allow_on_spec_frozen: bool = True
    allow_on_delivery_accepted: bool = True

    _check_acl = field_validator("destination_acl")(reject_secret_literal)


class ProjectExternalResource(ExternalConfigModel):
    resource_id: Identifier
    provider_id: Identifier
    category: ResourceCategory
    description: str = ""
    allowed_operations: list[Identifier] | None = None
    test: EnvTargetBinding | None = None
    prod: EnvTargetBinding | None = None
    publication: PublicationPolicyConfig | None = None

    _check_description = field_validator("description")(reject_secret_literal)

    def tools(self, provider: McpProviderConfig) -> set[str]:
        allowed = set(provider.operations if self.allowed_operations is None else self.allowed_operations)
        valid = {"af_inspect"}
        if self.category in KNOWLEDGE_CATEGORIES:
            valid.update({"af_kb_fetch", "af_kb_search"})
        if self.category in PUBLISH_CATEGORIES:
            valid.add("af_publish")
        if self.category in {"database", "config_center", "iam", "i18n", "ticket_platform"}:
            valid.update({"af_plan", "af_apply", "af_get_apply_status", "af_rollback", "af_acquire_lease", "af_release_lease"})
        if self.category == "i18n":
            valid.add("af_translate")
        return allowed & valid

    def reference(self, environment: Literal["test", "prod"]) -> dict:
        target = self.test if environment == "test" else self.prod
        return {
            "resource_id": self.resource_id,
            "category": self.category,
            "environment": environment,
            "physical_target_key": target.physical_target_key if target else self.resource_id,
            "params": dict(target.params) if target else {},
        }


class ProjectExternalGovernanceConfig(ExternalConfigModel):
    resources: dict[Identifier, ProjectExternalResource] = Field(default_factory=dict)
    prod_ticket_trigger: ProdTicketTrigger = "on_pr_merged"
    agent_env_allowlist: list[str] = Field(default_factory=list)

    @field_validator("agent_env_allowlist")
    @classmethod
    def _validate_allowlist(cls, names: list[str]) -> list[str]:
        for name in names:
            validate_env_var_name(name)
            if sensitive_name(name) or name.upper().startswith(("AF_MCP_", "PYTHON", "NODE_OPTIONS", "LD_")):
                raise ValueError("Agent environment additions must be non-sensitive runtime variables")
        return names

    def validate_bindings(self, providers: dict[str, McpProviderConfig]) -> None:
        for key, resource in self.resources.items():
            provider = providers.get(resource.provider_id)
            if key != resource.resource_id or provider is None or resource.category not in provider.categories:
                raise ValueError(f"Invalid organization provider binding for resource {key}")
            allowed = resource.tools(provider)
            if resource.allowed_operations is not None and not set(resource.allowed_operations) <= (allowed & provider.operations.keys()):
                raise ValueError(f"Resource {key} exceeds the organization operation ceiling")
            if resource.test and resource.test.isolation_mode == "shared_lease" and not (
                provider.supports_lease and {"af_acquire_lease", "af_release_lease"} <= allowed
            ):
                raise ValueError(f"Shared test resource {key} requires provider lease support")
            if resource.prod and resource.prod.isolation_mode != "isolated":
                raise ValueError(f"Production resource {key} cannot use a test lease")
            if resource.publication and resource.publication.enabled and (
                resource.category not in PUBLISH_CATEGORIES or "af_publish" not in allowed
            ):
                raise ValueError(f"Resource {key} is not an authorized publication destination")
