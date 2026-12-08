"""Offline adapter replay compatibility tests including >64KB single-line JSON frames & unknown events (TD §9.2)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agentforge.adapters.base import TaskDelegation
from agentforge.adapters.claude_code import ClaudeCodeAdapter
from agentforge.adapters.codex import CodexAdapter
from agentforge.adapters.runner import read_stream_chunked_lines


@pytest.mark.asyncio
async def test_bundled_codex_readiness_requires_a_working_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFORGE_CODEX_BUNDLED", "1")
    codex = tmp_path / "codex"
    codex.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  --version) echo 'codex-cli test' ;;\n"
        "  login) echo 'Logged in' ;;\n"
        "  exec) echo '--sandbox --output-schema' ;;\n"
        "  --sandbox)\n"
        "    if [ \"$AF_TEST_SANDBOX_FAIL\" = 1 ]; then echo 'sandbox unavailable' >&2; exit 1; fi\n"
        "    shift 4\n"
        "    exec \"$@\" ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    codex.chmod(0o755)
    adapter = CodexAdapter(str(codex))

    missing = await adapter.detect_capabilities()
    assert missing.authenticated and not missing.read_only_enforced
    assert missing.sandbox_error and "codex-code-mode-host" in missing.sandbox_error

    for name in ("codex-code-mode-host", "codex-exec-server"):
        helper = tmp_path / name
        helper.touch()
        helper.chmod(0o755)
    monkeypatch.setenv("AF_TEST_SANDBOX_FAIL", "1")
    denied = await adapter.detect_capabilities()
    assert not denied.read_only_enforced
    assert denied.sandbox_error and "sandbox unavailable" in denied.sandbox_error

    monkeypatch.delenv("AF_TEST_SANDBOX_FAIL")
    ready = await adapter.detect_capabilities()
    assert ready.read_only_enforced and ready.sandbox_error is None

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "cli_outputs"


def _replay(adapter, lines: list[str], tmp_path: Path):
    plan = adapter.build_plan(
        TaskDelegation(
            run_id="run_1",
            cycle=1,
            step_key="S3-CR",
            mode="read_only",
            objective="Review",
            prompt="Review code",
            workspace_path=tmp_path,
            workspace_commit_sha="a" * 40,
            output_dir=tmp_path,
            output_schema={"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"], "additionalProperties": False},
        ),
        tmp_path,
    )
    events = []
    first_sid = None
    for line in lines:
        ev = adapter.parse_line(line)
        if ev is not None:
            events.append(ev)
            if ev.session_id and first_sid is None:
                first_sid = ev.session_id
    structured, text, usage = adapter.finalize_output(plan, events)
    return plan, events, first_sid, structured, text, usage


def test_claude_code_4_replay_samples(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter()

    # 1. Normal completion
    lines = (FIXTURES_DIR / "claude_normal.jsonl").read_text(encoding="utf-8").splitlines()
    plan, events, sid, structured, text, usage = _replay(adapter, lines, tmp_path)
    assert sid == "sess_claude_001"
    assert structured == {"summary": "ok", "findings": []}
    assert usage is not None and usage.cost_usd == pytest.approx(0.0123)
    assert "--disallowedTools" in plan.args
    assert "Edit,Write,NotebookEdit,Bash,mcp__*" in plan.args
    assert "--bare" not in plan.args
    assert "--strict-mcp-config" not in plan.args

    # 2. Error exit
    err_lines = (FIXTURES_DIR / "claude_error.jsonl").read_text(encoding="utf-8").splitlines()
    _, err_events, err_sid, _, _, _ = _replay(adapter, err_lines, tmp_path)
    assert err_sid == "sess_claude_err"
    assert any(e.error_text and "Authentication expired" in e.error_text for e in err_events)

    # 3. Resume response
    res_lines = (FIXTURES_DIR / "claude_resume.jsonl").read_text(encoding="utf-8").splitlines()
    _, _, res_sid, _, res_text, res_usage = _replay(adapter, res_lines, tmp_path)
    assert res_sid == "sess_claude_001"
    assert "REQ-001" in res_text
    assert res_usage is not None and res_usage.cost_usd == pytest.approx(0.0255)

    # 4. Unknown events + >64KB single-line JSON frame
    huge_payload = "x" * 120_000
    unknown_and_huge = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "sess_huge"}),
        json.dumps({"type": "future_unknown_telemetry_event", "nested": {"v": 99}}),
        json.dumps({"type": "result", "session_id": "sess_huge", "is_error": False, "result": huge_payload, "total_cost_usd": 0.05}),
    ]
    _, _, huge_sid, _, huge_text, _ = _replay(adapter, unknown_and_huge, tmp_path)
    assert huge_sid == "sess_huge"
    assert len(huge_text) == 120_000


def test_codex_4_replay_samples_and_readonly_security_and_resume_downgrade(tmp_path: Path) -> None:
    adapter = CodexAdapter()

    # 1. Normal completion + verify -c mcp_servers={} and NO --trust / NO --full-auto
    lines = (FIXTURES_DIR / "codex_normal.jsonl").read_text(encoding="utf-8").splitlines()
    plan, _, sid, structured, _, usage = _replay(adapter, lines, tmp_path)
    assert sid == "thr_codex_001"
    assert structured == {"summary": "clean", "findings": []}
    assert usage is not None and usage.input_tokens == 1500 and usage.output_tokens == 240
    assert "-c" in plan.args and "mcp_servers={}" in plan.args
    assert "--trust" not in plan.args
    assert "--full-auto" not in plan.args

    # 2. Error exit
    err_lines = (FIXTURES_DIR / "codex_error.jsonl").read_text(encoding="utf-8").splitlines()
    _, err_events, err_sid, _, _, _ = _replay(adapter, err_lines, tmp_path)
    assert err_sid == "thr_codex_err"
    assert any(e.error_text and "Rate limit" in e.error_text for e in err_events)

    # 3. Resume response (multi-turn usage aggregation + read-only structured downgrade check!)
    res_lines = (FIXTURES_DIR / "codex_resume.jsonl").read_text(encoding="utf-8").splitlines()
    _, _, _, _, res_text, res_usage = _replay(adapter, res_lines, tmp_path)
    assert "AC-001" in res_text
    assert res_usage is not None and res_usage.input_tokens == 1300 and res_usage.output_tokens == 300

    # Verify TD §3.5: read_only + output_schema + session_id_to_resume MUST downgrade to fresh session
    downgraded_plan = adapter.build_plan(
        TaskDelegation(
            run_id="run_1",
            cycle=1,
            step_key="S2-Plan",
            mode="read_only",
            objective="Plan",
            prompt="Fix plan",
            workspace_path=tmp_path,
            workspace_commit_sha="a" * 40,
            output_dir=tmp_path,
            session_id_to_resume="thr_codex_001",
            output_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        ),
        tmp_path,
    )
    assert downgraded_plan.downgraded_new_session is True
    assert downgraded_plan.session_resumed is False
    assert "resume" not in downgraded_plan.args
    assert "--output-schema" in downgraded_plan.args


@pytest.mark.asyncio
async def test_chunked_stream_reader_handles_over_64kb_single_line() -> None:
    """TD §3.2 & §9.2: Ensure >64KB (~150KB) single-line JSON frame never raises LimitOverrunError."""
    reader = asyncio.StreamReader(limit=65536)
    huge_line = json.dumps({"type": "result", "blob": "A" * 150_000})
    reader.feed_data((huge_line + "\n").encode("utf-8"))
    reader.feed_eof()

    captured: list[str] = []
    await read_stream_chunked_lines(reader, captured.append)
    assert len(captured) == 1
    parsed = json.loads(captured[0])
    assert len(parsed["blob"]) == 150_000
