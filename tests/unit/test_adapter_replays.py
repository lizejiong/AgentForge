"""Unit tests for Claude/Codex adapters, sandbox readiness, JSONL replay, and chunked stream reading."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agentforge.adapters.base import TaskDelegation
from agentforge.adapters.claude_code import ClaudeCodeAdapter
from agentforge.adapters.codex import CodexAdapter
from agentforge.adapters.runner import read_stream_chunked_lines

_CLAUDE_NORMAL = [
    '{"type":"system","subtype":"init","session_id":"sess_claude_001","tools":["Read","Glob","Grep"]}',
    '{"type":"assistant","session_id":"sess_claude_001","message":{"content":[{"type":"text","text":"Analyzing..."}]}}',
    '{"type":"result","subtype":"success","session_id":"sess_claude_001","is_error":false,"result":"{\\"summary\\":\\"ok\\",\\"findings\\":[]}","structured_output":{"summary":"ok","findings":[]},"total_cost_usd":0.0123,"usage":{"input_tokens":1200,"output_tokens":350}}',
]
_CLAUDE_ERROR = [
    '{"type":"system","subtype":"init","session_id":"sess_claude_err"}',
    '{"type":"result","subtype":"error","session_id":"sess_claude_err","is_error":true,"result":"Authentication expired: please re-login","total_cost_usd":0.0}',
]
_CLAUDE_RESUME = [
    '{"type":"system","subtype":"init","session_id":"sess_claude_001"}',
    '{"type":"result","subtype":"success","session_id":"sess_claude_001","is_error":false,"result":"# Updated PRD\\n\\n- REQ-001\\n- AC-001: Works","total_cost_usd":0.0255,"usage":{"input_tokens":2100,"output_tokens":500}}',
]
_CODEX_NORMAL = [
    '{"type":"thread.started","thread_id":"thr_codex_001"}',
    '{"type":"turn.started"}',
    '{"type":"item.completed","item":{"id":"item_1","type":"agent_message","text":"{\\"summary\\":\\"clean\\",\\"findings\\":[]}"}}',
    '{"type":"turn.completed","usage":{"input_tokens":1500,"output_tokens":240}}',
]
_CODEX_ERROR = [
    '{"type":"thread.started","thread_id":"thr_codex_err"}',
    '{"type":"turn.failed","error":{"message":"Rate limit exceeded (429)"}}',
]
_CODEX_RESUME = [
    '{"type":"thread.started","thread_id":"thr_codex_001"}',
    '{"type":"item.completed","item":{"id":"item_2","type":"agent_message","text":"# Updated TD\\n\\nCovers AC-001"}}',
    '{"type":"turn.completed","usage":{"input_tokens":900,"output_tokens":180}}',
    '{"type":"turn.completed","usage":{"input_tokens":400,"output_tokens":120}}',
]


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
            output_schema={
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
                "additionalProperties": False,
            },
        ),
        tmp_path,
    )
    events = [ev for line in lines if (ev := adapter.parse_line(line)) is not None]
    first_sid = next((ev.session_id for ev in events if ev.session_id), None)
    structured, text, usage = adapter.finalize_output(plan, events)
    return plan, events, first_sid, structured, text, usage


async def test_bundled_codex_readiness_requires_a_working_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFORGE_CODEX_BUNDLED", "1")
    codex = tmp_path / "codex"
    codex.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  --version) echo 'codex-cli test' ;;\n"
        "  login) echo 'Logged in' ;;\n"
        "  exec) echo '--sandbox --output-schema' ;;\n"
        "  --sandbox)\n"
        '    if [ "$AF_TEST_SANDBOX_FAIL" = 1 ]; then echo \'sandbox unavailable\' >&2; exit 1; fi\n'
        "    shift 4\n"
        '    exec "$@" ;;\n'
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
    assert not denied.read_only_enforced and denied.sandbox_error and "sandbox unavailable" in denied.sandbox_error

    monkeypatch.delenv("AF_TEST_SANDBOX_FAIL")
    ready = await adapter.detect_capabilities()
    assert ready.read_only_enforced and ready.sandbox_error is None


def test_claude_code_replay_and_readonly_flags(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter()

    plan, _, sid, structured, _, usage = _replay(adapter, _CLAUDE_NORMAL, tmp_path)
    assert sid == "sess_claude_001"
    assert structured == {"summary": "ok", "findings": []}
    assert usage is not None and usage.cost_usd == pytest.approx(0.0123)
    assert "--disallowedTools" in plan.args and "Edit,Write,NotebookEdit,Bash,mcp__*" in plan.args
    assert "--bare" not in plan.args and "--strict-mcp-config" not in plan.args

    _, err_events, err_sid, _, _, _ = _replay(adapter, _CLAUDE_ERROR, tmp_path)
    assert err_sid == "sess_claude_err"
    assert any(e.error_text and "Authentication expired" in e.error_text for e in err_events)

    _, _, res_sid, _, res_text, res_usage = _replay(adapter, _CLAUDE_RESUME, tmp_path)
    assert res_sid == "sess_claude_001" and "REQ-001" in res_text
    assert res_usage is not None and res_usage.cost_usd == pytest.approx(0.0255)

    # Unknown events ignored and >64KB single-line payload preserved
    huge_payload = "x" * 120_000
    unknown_and_huge = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "sess_huge"}),
        json.dumps({"type": "future_unknown_telemetry_event", "nested": {"v": 99}}),
        json.dumps({"type": "result", "session_id": "sess_huge", "is_error": False, "result": huge_payload, "total_cost_usd": 0.05}),
    ]
    _, _, huge_sid, _, huge_text, _ = _replay(adapter, unknown_and_huge, tmp_path)
    assert huge_sid == "sess_huge" and len(huge_text) == 120_000


def test_codex_replay_readonly_flags_and_resume_downgrade(tmp_path: Path) -> None:
    adapter = CodexAdapter()

    plan, _, sid, structured, _, usage = _replay(adapter, _CODEX_NORMAL, tmp_path)
    assert sid == "thr_codex_001"
    assert structured == {"summary": "clean", "findings": []}
    assert usage is not None and (usage.input_tokens, usage.output_tokens) == (1500, 240)
    assert "-c" in plan.args and "mcp_servers={}" in plan.args
    assert "--trust" not in plan.args and "--full-auto" not in plan.args

    _, err_events, err_sid, _, _, _ = _replay(adapter, _CODEX_ERROR, tmp_path)
    assert err_sid == "thr_codex_err"
    assert any(e.error_text and "Rate limit" in e.error_text for e in err_events)

    _, _, _, _, res_text, res_usage = _replay(adapter, _CODEX_RESUME, tmp_path)
    assert "AC-001" in res_text
    assert res_usage is not None and (res_usage.input_tokens, res_usage.output_tokens) == (1300, 300)

    # read_only + output_schema + session_id_to_resume must downgrade to a fresh session
    downgraded = adapter.build_plan(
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
    assert downgraded.downgraded_new_session is True and downgraded.session_resumed is False
    assert "resume" not in downgraded.args and "--output-schema" in downgraded.args


async def test_chunked_stream_reader_handles_over_64kb_single_line() -> None:
    reader = asyncio.StreamReader(limit=65536)
    reader.feed_data((json.dumps({"type": "result", "blob": "A" * 150_000}) + "\n").encode("utf-8"))
    reader.feed_eof()

    captured: list[str] = []
    await read_stream_chunked_lines(reader, captured.append)
    assert len(captured) == 1
    assert len(json.loads(captured[0])["blob"]) == 150_000


def test_adapters_pass_multimodal_image_paths(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    img_dir = tmp_path / "images"
    img_dir.mkdir()
    img = img_dir / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")

    delegation = TaskDelegation(
        run_id="run_img",
        cycle=1,
        step_key="R-Plan",
        mode="read_only",
        objective="Plan",
        prompt="Inspect shot.png",
        workspace_path=ws,
        workspace_commit_sha="a" * 40,
        output_dir=ws,
        image_paths=[img],
    )

    codex_plan = CodexAdapter().build_plan(delegation, tmp_path / "codex_tmp")
    assert "-i" in codex_plan.args and str(img) in codex_plan.args

    resumed_with_img = TaskDelegation(
        run_id="run_img",
        cycle=1,
        step_key="S2-Task:TASK-001",
        mode="workspace_write",
        objective="Implement",
        prompt="Inspect shot.png",
        workspace_path=ws,
        workspace_commit_sha="a" * 40,
        output_dir=ws,
        session_id_to_resume="thr_codex_001",
        image_paths=[img],
    )
    codex_downgraded = CodexAdapter().build_plan(resumed_with_img, tmp_path / "codex_tmp2")
    assert codex_downgraded.downgraded_new_session is True
    assert "resume" not in codex_downgraded.args
    assert "-i" in codex_downgraded.args and str(img) in codex_downgraded.args

    claude_plan = ClaudeCodeAdapter().build_plan(delegation, tmp_path / "claude_tmp")
    assert "--add-dir" in claude_plan.args and str(img_dir.resolve()) in claude_plan.args


def test_claude_code_passes_max_budget_in_readonly_and_write_modes(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter()
    for mode in ("read_only", "workspace_write"):
        plan = adapter.build_plan(
            TaskDelegation(
                run_id="run_budget",
                cycle=1,
                step_key="S3-CR",
                mode=mode,
                objective="Check budget flag",
                prompt="Inspect",
                workspace_path=tmp_path,
                workspace_commit_sha="a" * 40,
                output_dir=tmp_path,
                max_budget_usd=1.25,
            ),
            tmp_path,
        )
        assert "--max-budget-usd" in plan.args
        idx = plan.args.index("--max-budget-usd")
        assert plan.args[idx + 1] == "1.25"


async def test_runner_marks_failed_when_final_event_is_error_despite_zero_exit(tmp_path: Path) -> None:
    from agentforge.adapters.base import ExitReason
    from agentforge.adapters.runner import InvocationRunner
    from agentforge.kernel.store import SqliteStateStore

    fake_claude = tmp_path / "fake_claude"
    fake_claude.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  --version) echo '2.0.0 (Claude Code)'; exit 0 ;;\n"
        "  auth) echo '{\"loggedIn\":true}'; exit 0 ;;\n"
        "  --help) echo '--allowedTools --disallowedTools --json-schema'; exit 0 ;;\n"
        "esac\n"
        'echo \'{"type":"system","subtype":"init","session_id":"sess_err_0"}\'\n'
        'echo \'{"type":"result","subtype":"error","session_id":"sess_err_0","is_error":true,"result":"Budget limit exceeded"}\'\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)

    store = SqliteStateStore(tmp_path / "state.db")
    runner = InvocationRunner(store=store, state_root=tmp_path / "state", run_slug="slug_err")
    adapter = ClaudeCodeAdapter(binary=str(fake_claude))
    res = await runner.invoke(
        adapter,
        TaskDelegation(
            run_id="run_err_0",
            cycle=1,
            step_key="S3-CR",
            mode="read_only",
            objective="Review",
            prompt="Review code",
            workspace_path=tmp_path,
            workspace_commit_sha="a" * 40,
            output_dir=tmp_path,
        ),
    )
    assert res.record.exit_code == 0
    assert res.record.exit_reason == ExitReason.FAILED
    assert res.record.error_summary and "Budget limit exceeded" in res.record.error_summary


