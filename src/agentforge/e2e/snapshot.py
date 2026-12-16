"""Deterministic canonical serialization and SHA-256 snapshot helpers for E2E acceptance."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from agentforge.e2e.models import E2eAcceptanceSnapshot, E2eTestPlan


def canonical_json_dumps(payload: Any) -> str:
    """Serialize payload deterministically with sorted keys and compact separators."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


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


def normalize_plan_for_hash(plan: E2eTestPlan) -> dict[str, Any]:
    """Build a canonical dict of an E2eTestPlan for deterministic plan_hash computation."""
    sorted_cases = sorted(plan.cases, key=lambda c: c.case_id)
    return {
        "enabled": plan.enabled,
        "target_repo_id": plan.target_repo_id.strip() if plan.target_repo_id else None,
        "regression_tags": sorted(set(t.strip() for t in plan.regression_tags if t.strip())),
        "cases": [
            {
                "case_id": c.case_id,
                "ac_ids": sorted(set(a.strip() for a in c.ac_ids if a.strip())),
                "action": c.action,
                "target_path": c.target_path,
                "required": c.required,
                "kind": c.kind,
            }
            for c in sorted_cases
        ],
    }


def compute_plan_hash(plan: E2eTestPlan) -> str:
    """Compute deterministic `sha256:<hex>` digest for an E2eTestPlan."""
    serialized = canonical_json_dumps(normalize_plan_for_hash(plan))
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def build_acceptance_snapshot(
    versions: Mapping[str, str],
    plan: E2eTestPlan,
    revision: int = 1,
) -> E2eAcceptanceSnapshot:
    """Construct a canonical E2eAcceptanceSnapshot from repo versions, plan, and revision."""
    return E2eAcceptanceSnapshot(
        versions=normalize_versions(versions),
        plan_hash=compute_plan_hash(plan),
        revision=revision,
    )


def compute_snapshot_digest(snapshot: E2eAcceptanceSnapshot) -> str:
    """Compute deterministic `sha256:<hex>` digest of an E2eAcceptanceSnapshot."""
    payload = {
        "versions": normalize_versions(snapshot.versions),
        "plan_hash": snapshot.plan_hash,
        "revision": snapshot.revision,
    }
    digest = hashlib.sha256(canonical_json_dumps(payload).encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def snapshots_match(
    left: E2eAcceptanceSnapshot | None,
    right: E2eAcceptanceSnapshot | None,
) -> bool:
    """Return True iff both snapshots are present and canonically identical."""
    if left is None or right is None:
        return False
    return compute_snapshot_digest(left) == compute_snapshot_digest(right)
