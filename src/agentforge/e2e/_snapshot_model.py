"""Canonical acceptance snapshot and repository version normalization."""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)


def normalize_versions(versions: Mapping[str, str]) -> dict[str, str]:
    """Normalize repo -> commit SHA mapping with sorted keys and stripped values."""
    if not versions:
        raise ValueError("versions cannot be empty")
    normalized: dict[str, str] = {}
    for raw_repo in versions:
        clean_repo = raw_repo.strip()
        clean_sha = versions[raw_repo].strip()
        if not clean_repo:
            raise ValueError("versions cannot contain a blank repo_id")
        if not clean_sha:
            raise ValueError(f"versions[{clean_repo!r}] cannot be blank")
        if clean_repo in normalized:
            raise ValueError(f"duplicate repo_id in versions after normalization: {clean_repo!r}")
        normalized[clean_repo] = clean_sha
    return {k: normalized[k] for k in sorted(normalized.keys())}


class E2eAcceptanceSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    versions: dict[str, str] = Field(min_length=1)
    plan_hash: str = Field(min_length=1)
    revision: int = Field(ge=1)
    external_env_targets: dict[str, str] = Field(default_factory=dict)
    external_env_versions: dict[str, str] = Field(default_factory=dict)
    external_receipt_digests: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _external_fields_match(self) -> E2eAcceptanceSnapshot:
        if self.external_env_targets.keys() != self.external_env_versions.keys() or (
            self.external_receipt_digests.keys() - self.external_env_targets.keys()
        ):
            raise ValueError("External E2E snapshot targets, versions and receipts are inconsistent")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent_environment(self, serialize):
        data = serialize(self)
        for key in ("external_env_targets", "external_env_versions", "external_receipt_digests"):
            if not data.get(key):
                data.pop(key, None)
        return data

    @field_validator("versions")
    @classmethod
    def _normalize_versions(cls, v: dict[str, str]) -> dict[str, str]:
        return normalize_versions(v)
