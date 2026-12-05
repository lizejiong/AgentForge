"""Unit tests for Pydantic contracts, Strict JSON Schema sanitizer, Markdown anchors, and project detector."""

from __future__ import annotations

import json
from pathlib import Path

from agentforge.config.detector import detect_project_config
from agentforge.contracts.base import ArtifactHeader, to_strict_json_schema
from agentforge.contracts.impl import TaskDAGPayload
from agentforge.contracts.spec import validate_prd_markdown, validate_td_markdown
from agentforge.contracts.verify import FindingsPayload, TriageResult


def _assert_strict_object_rules(schema: dict) -> None:
    if schema.get("type") == "object":
        assert schema.get("additionalProperties") is False
        props = schema.get("properties", {})
        assert set(schema.get("required", [])) == set(props.keys())
        for sub in props.values():
            _assert_strict_object_rules(sub)
    if "items" in schema and isinstance(schema["items"], dict):
        _assert_strict_object_rules(schema["items"])
    for key in ("anyOf", "allOf"):
        if key in schema:
            for branch in schema[key]:
                _assert_strict_object_rules(branch)
    assert "$defs" not in schema
    assert "$ref" not in schema
    assert "default" not in schema


def test_strict_json_schema_sanitization() -> None:
    for model_cls in (TaskDAGPayload, FindingsPayload, TriageResult):
        strict = to_strict_json_schema(model_cls)
        _assert_strict_object_rules(strict)
        # Must be cleanly JSON-serializable for CLI flags
        serialized = json.dumps(strict)
        assert '"additionalProperties": false' in serialized


def test_artifact_header_has_no_per_file_content_hash() -> None:
    h = ArtifactHeader(
        artifact_id="REQ-001",
        artifact_type="prd",
        run_id="run_123",
        stage="stage1",
        producer="engine:kernel",
    )
    dumped = h.model_dump()
    assert "content_hash" not in dumped
    assert dumped["schema_version"] == "0.1"


def test_prd_and_td_markdown_anchor_validation() -> None:
    valid_prd = """# Refund Feature PRD
## Goals
Enable order refund.
- REQ-001: Support refund API
- AC-001: Valid paid order can be refunded cleanly
- AC-002 [optional]: Emit refund telemetry metric
"""
    res = validate_prd_markdown(valid_prd)
    assert res.valid
    assert res.req_ids == ["REQ-001"]
    assert len(res.acs) == 2
    assert res.acs[0].id == "AC-001" and res.acs[0].required is True
    assert res.acs[1].id == "AC-002" and res.acs[1].required is False

    bad_prd = "# Tiny\nNo IDs here at all, even if we make this sentence longer than fifty characters."
    bad_res = validate_prd_markdown(bad_prd)
    assert not bad_res.valid
    assert any("REQ-*" in e for e in bad_res.errors)
    assert any("AC-*" in e for e in bad_res.errors)

    td_missing_ac = "# Technical Design\nDetailed architecture for refund without citing the required identifier."
    td_res = validate_td_markdown(td_missing_ac, required_acs=["AC-001"])
    assert not td_res.valid
    assert any("AC-001" in e for e in td_res.errors)

    td_ok = "# Technical Design\nDetailed architecture implementing AC-001 in `src/refund.py`."
    assert validate_td_markdown(td_ok, required_acs=["AC-001"]).valid


def test_project_command_detector(tmp_path: Path) -> None:
    # Python repo
    py_dir = tmp_path / "pyrepo"
    py_dir.mkdir()
    (py_dir / "pyproject.toml").write_text("[project]\nname='demo'\n[tool.ruff]\n", encoding="utf-8")
    py_cfg = detect_project_config(py_dir)
    assert py_cfg.test == "pytest"
    assert py_cfg.lint == "ruff check ."

    # JS/TS repo with custom scripts.test (must preserve project script instead of rewriting to bare npx jest)
    js_dir = tmp_path / "jsrepo"
    js_dir.mkdir()
    (js_dir / "package.json").write_text(
        json.dumps(
            {
                "scripts": {
                    "build": "vite build",
                    "test": "node scripts/prepare-fixtures.js && jest --config jest.integration.js",
                },
                "devDependencies": {"jest": "^29.0.0"},
            }
        ),
        encoding="utf-8",
    )
    js_cfg = detect_project_config(js_dir)
    assert js_cfg.test == "npm test"
    assert js_cfg.build == "npm run build"

    # JS/TS pnpm repo with scripts.test -> pnpm test
    pnpm_dir = tmp_path / "pnpmrepo"
    pnpm_dir.mkdir()
    (pnpm_dir / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (pnpm_dir / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "^2.0.0"}}),
        encoding="utf-8",
    )
    pnpm_cfg = detect_project_config(pnpm_dir)
    assert pnpm_cfg.test == "pnpm test"

    # JS/TS repo with npm init placeholder scripts.test -> fall back to vitest dependency if present, else None
    js_fallback = tmp_path / "jsfallback"
    js_fallback.mkdir()
    (js_fallback / "package.json").write_text(
        json.dumps(
            {
                "scripts": {"test": 'echo "Error: no test specified" && exit 1'},
                "devDependencies": {"vitest": "^2.0.0"},
            }
        ),
        encoding="utf-8",
    )
    assert detect_project_config(js_fallback).test == "npx vitest run"

    js_empty = tmp_path / "jsempty"
    js_empty.mkdir()
    (js_empty / "package.json").write_text(
        json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}),
        encoding="utf-8",
    )
    assert detect_project_config(js_empty).test is None

    # Go repo
    go_dir = tmp_path / "gorepo"
    go_dir.mkdir()
    (go_dir / "go.mod").write_text("module example.com/demo\ngo 1.22\n", encoding="utf-8")
    go_cfg = detect_project_config(go_dir)
    assert go_cfg.test == "go test ./..."
    assert go_cfg.build == "go build ./..."
