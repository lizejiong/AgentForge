"""Unit tests for strict JSON schema sanitization, Markdown spec anchors, and project command detection."""

from __future__ import annotations

import json
from pathlib import Path

from agentforge.config.detector import detect_project_config
from agentforge.contracts.base import to_strict_json_schema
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
    if isinstance(schema.get("items"), dict):
        _assert_strict_object_rules(schema["items"])
    for key in ("anyOf", "allOf"):
        for branch in schema.get(key, []):
            _assert_strict_object_rules(branch)
    assert "$defs" not in schema and "$ref" not in schema and "default" not in schema


def test_strict_json_schema_sanitization() -> None:
    for model_cls in (TaskDAGPayload, FindingsPayload, TriageResult):
        strict = to_strict_json_schema(model_cls)
        _assert_strict_object_rules(strict)
        assert '"additionalProperties": false' in json.dumps(strict)


def test_prd_and_td_markdown_anchor_validation() -> None:
    res = validate_prd_markdown(
        "# Refund Feature PRD\n"
        "- REQ-001: Support refund API\n"
        "- AC-001: Valid paid order can be refunded cleanly\n"
        "- AC-002 [optional]: Emit refund telemetry metric\n"
        "- AC-003: Support optional timeout parameter with default 30s\n"
    )
    assert res.valid and res.req_ids == ["REQ-001"]
    assert [(ac.id, ac.required) for ac in res.acs] == [
        ("AC-001", True),
        ("AC-002", False),
        ("AC-003", True),
    ]

    bad = validate_prd_markdown("# Tiny\nNo IDs here at all, even if this sentence is longer than fifty characters.")
    assert not bad.valid
    assert any("REQ-*" in e for e in bad.errors) and any("AC-*" in e for e in bad.errors)

    td_missing = validate_td_markdown("# Technical Design\nDetailed architecture without citing the required identifier.", ["AC-001"])
    assert not td_missing.valid and any("AC-001" in e for e in td_missing.errors)
    assert validate_td_markdown("# Technical Design\nDetailed architecture implementing AC-001 in `src/refund.py`.", ["AC-001"]).valid


def test_project_command_detector(tmp_path: Path) -> None:
    def _repo(name: str, files: dict[str, str]):
        root = tmp_path / name
        root.mkdir()
        for rel, content in files.items():
            (root / rel).write_text(content, encoding="utf-8")
        return detect_project_config(root)

    py = _repo("py", {"pyproject.toml": "[project]\nname='demo'\n[tool.ruff]\n"})
    assert (py.test, py.lint) == ("pytest", "ruff check .")

    js = _repo("js", {
        "package.json": json.dumps({
            "scripts": {"build": "vite build", "test": "node scripts/prep.js && jest --config jest.int.js"},
            "devDependencies": {"jest": "^29.0.0"},
        }),
    })
    assert (js.test, js.build) == ("npm test", "npm run build")

    pnpm = _repo("pnpm", {
        "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
        "package.json": json.dumps({"scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "^2.0.0"}}),
    })
    assert pnpm.test == "pnpm test"

    placeholder = 'echo "Error: no test specified" && exit 1'
    assert _repo("js_vitest", {"package.json": json.dumps({"scripts": {"test": placeholder}, "devDependencies": {"vitest": "^2.0.0"}})}).test == "npx vitest run"
    assert _repo("js_empty", {"package.json": json.dumps({"scripts": {"test": placeholder}})}).test is None

    go = _repo("go", {"go.mod": "module example.com/demo\ngo 1.22\n"})
    assert (go.test, go.build) == ("go test ./...", "go build ./...")
