"""Persisted external resource contracts and canonical digests."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


def external_digest(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Version = Annotated[str, StringConstraints(min_length=1, max_length=512)]
Risk = Literal["low", "medium", "high"]


class ExternalModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ExternalDocRefInput(ExternalModel):
    resource_id: Text | None = None
    doc_id: Text | None = None
    doc_url: Text | None = None

    @model_validator(mode="after")
    def _one_identifier(self) -> ExternalDocRefInput:
        if (self.doc_id is None) == (self.doc_url is None):
            raise ValueError("Choose a document ID or a document URL")
        return self


class ExternalReference(ExternalModel):
    provider_id: str
    resource_id: str
    doc_id: str
    doc_version: str = ""
    title: str = ""
    usage: str = ""
    observed_at: str = ""
    stale: bool = False
    verification_status: Literal["unverified", "verified_match", "drift_detected"] = "unverified"
    verified_against: str = ""


class FilePayload(ExternalModel):
    path: Text


class InlinePayload(ExternalModel):
    value: Any


class ExternalChange(ExternalModel):
    change_id: Text
    resource_id: Text
    target_object: Text
    operation: Literal["create", "update", "delete", "upsert", "grant", "revoke", "migrate"]
    change_type: Literal["sql_migration", "configuration", "permission", "translation"]
    environment: Literal["test", "prod", "both"] = "both"
    summary: Text
    req_ids: list[Text] = Field(min_length=1)
    ac_refs: list[Text] = Field(min_length=1)
    payload_or_path: FilePayload | InlinePayload

    @model_validator(mode="after")
    def _validate_payload(self) -> ExternalChange:
        if self.change_type == "sql_migration" and not isinstance(self.payload_or_path, FilePayload):
            raise ValueError("SQL migrations require a tracked payload file")
        return self


class ExternalChangesManifest(ExternalModel):
    external_changes: list[ExternalChange] = Field(max_length=200)


class StaticCheck(ExternalModel):
    rule_id: Text
    passed: bool
    severity: Literal["blocker", "warning", "info"]
    message: str = ""


class DiffItem(ExternalModel):
    target_object: Text
    action: Text
    before: Any = None
    after: Any = None


class ChangePlan(ExternalModel):
    ok: Literal[True]
    plan_id: Version
    plan_hash: Version
    expected_version: Version
    risk_level: Risk
    reversible: bool
    snapshot_ref: Version | None = None
    static_checks: list[StaticCheck]
    diff_items: list[DiffItem]

    @model_validator(mode="after")
    def _reversible_has_snapshot(self) -> ChangePlan:
        if self.reversible and not self.snapshot_ref:
            raise ValueError("A reversible plan requires a pre-apply snapshot")
        return self


class ApplyReceipt(ExternalModel):
    ok: Literal[True] = True
    apply_status: Literal["applied", "ticket_created"]
    snapshot_id: Version | None = None
    after_version: Version | None = None
    ticket_id: Version | None = None
    ticket_url: str | None = None
    ticket_status: Version | None = None

    @model_validator(mode="after")
    def _require_receipt(self) -> ApplyReceipt:
        if self.apply_status == "applied" and self.after_version is None:
            raise ValueError("Direct apply requires an observed version")
        if self.apply_status == "ticket_created" and not (self.ticket_id and self.ticket_url and self.ticket_status):
            raise ValueError("Ticket creation requires a ticket ID, link and status")
        return self


class ExternalStateObservation(ExternalModel):
    physical_target_key: Text
    current_version: Version


class ExternalDriftEvidence(ExternalModel):
    resource_id: str
    physical_target_key: str
    expected_version: str | None = None
    observed_version: str | None = None
    related_apply_id: str | None = None
    failed_check: str = ""
    observation_status: Literal["confirmed_drift", "unobserved_pending"]
    owner_hint: str = ""
    summary: str


class ClarificationDecisionAudit(ExternalModel):
    actor: Text
    confirmed_at: str
    revision: int = Field(ge=1)
    evidence_refs: list[str] = Field(default_factory=list)
