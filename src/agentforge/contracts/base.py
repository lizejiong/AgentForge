"""Common artifact header, SHA-256 utilities, ID validation, and Strict JSON Schema sanitizer."""

from __future__ import annotations

import copy
import hashlib
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

ID_PATTERN = re.compile(r"^(REQ|AC|TASK|FND|TEST|VER)-[A-Za-z0-9][A-Za-z0-9._-]*$")


def validate_id_prefix(value: str, prefix: str) -> str:
    expected = f"{prefix}-"
    if not value.startswith(expected) or len(value) <= len(expected):
        raise ValueError(f"ID '{value}' must start with '{expected}'")
    if not ID_PATTERN.match(value):
        raise ValueError(f"ID '{value}' contains invalid characters")
    return value


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class FileDigest(BaseModel):
    path: str
    sha256: str


class ArtifactHeader(BaseModel):
    """Common metadata header for structured YAML artifacts (no per-file content hash)."""

    artifact_id: str
    artifact_type: str
    schema_version: Literal["0.1"] = "0.1"
    run_id: str
    stage: Literal["stage1", "stage2", "stage3"]
    version: int = 1
    status: Literal["draft", "frozen", "superseded"] = "draft"
    producer: str
    derived_from: list[str] = Field(default_factory=list)


# Keywords unsupported or problematic under OpenAI / Claude Strict Structured Output
_UNSUPPORTED_STRICT_KEYS = {
    "default",
    "title",
    "$defs",
    "definitions",
    "examples",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minItems",
    "maxItems",
    "uniqueItems",
    "pattern",
    "format",
    "const",
}


def _resolve_and_sanitize(
    node: Any,
    defs: dict[str, Any],
    seen_refs: frozenset[str],
) -> Any:
    if isinstance(node, list):
        return [_resolve_and_sanitize(item, defs, seen_refs) for item in node]
    if not isinstance(node, dict):
        return node

    # Inline $ref from $defs
    if "$ref" in node:
        ref = node["$ref"]
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            def_name = ref.split("/", 2)[-1]
            if def_name in defs and def_name not in seen_refs:
                target = copy.deepcopy(defs[def_name])
                # Preserve description from referring node if present
                if "description" in node and "description" not in target:
                    target["description"] = node["description"]
                return _resolve_and_sanitize(target, defs, seen_refs | {def_name})

    out: dict[str, Any] = {}
    for k, v in node.items():
        if k in _UNSUPPORTED_STRICT_KEYS:
            if k == "const":
                # Convert const to single-value enum for strict compatibility
                out["enum"] = [v]
            continue
        if k == "properties" and isinstance(v, dict):
            out["properties"] = {
                prop_name: _resolve_and_sanitize(prop_schema, defs, seen_refs)
                for prop_name, prop_schema in v.items()
            }
        elif k in ("anyOf", "oneOf", "allOf") and isinstance(v, list):
            # Strict mode prefers anyOf; convert oneOf/allOf carefully
            sanitized_list = [_resolve_and_sanitize(sub, defs, seen_refs) for sub in v]
            if k == "allOf" and len(sanitized_list) == 1:
                out.update(sanitized_list[0])
            else:
                target_key = "anyOf" if k == "oneOf" else k
                out[target_key] = sanitized_list
        elif k == "items":
            out["items"] = _resolve_and_sanitize(v, defs, seen_refs)
        elif k == "additionalProperties":
            # Overridden below for objects
            continue
        else:
            out[k] = _resolve_and_sanitize(v, defs, seen_refs)

    # Enforce strict object rules: additionalProperties: false & all properties required
    if out.get("type") == "object" or "properties" in out:
        out["type"] = "object"
        props = out.setdefault("properties", {})
        out["additionalProperties"] = False
        out["required"] = list(props.keys())

    return out


def to_strict_json_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    """Generate a strict JSON Schema compatible with both Claude Code and OpenAI Codex.

    - Inlines $defs / $ref
    - Sets additionalProperties: false on every object
    - Lists all object properties in required
    - Strips unsupported keywords (default, title, numeric/string bounds, etc.)
    """
    raw = model_cls.model_json_schema()
    defs = raw.get("$defs", {}) if isinstance(raw, dict) else {}
    sanitized = _resolve_and_sanitize(raw, defs, frozenset())
    if not isinstance(sanitized, dict):
        raise ValueError("Sanitized schema must be a JSON object")
    sanitized["type"] = "object"
    sanitized["additionalProperties"] = False
    if "properties" in sanitized:
        sanitized["required"] = list(sanitized["properties"].keys())
    return sanitized
