"""Unit tests for Claude/Codex/Agy adapters, sandbox readiness, JSONL replay, and chunked stream reading."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agentforge.adapters.agy import AgyAdapter
from agentforge.adapters.base import TaskDelegation
from agentforge.adapters.claude_code import ClaudeCodeAdapter
from agentforge.adapters.codex import CodexAdapter
from agentforge.adapters.runner import get_adapter, read_stream_chunked_lines
from agentforge.config.schema import AgentConfig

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
_AGY_NORMAL = [
    '{"event":"init","conversation_id":"conv_agy_001","init":{"cwd":"/repo","tools":["read_file","write_file"],"permission_mode":"request-review"}}',
    '{"event":"step_update","step_update":{"conversation_id":"conv_agy_001","step_index":1,"state":"DONE","step_type":"tool","tool_name":"read_file"}}',
    '{"event":"step_update","step_update":{"conversation_id":"conv_agy_001","step_index":2,"state":"ACTIVE","step_type":"agent_response","text_delta":"Analyzing changes..."}}',
    '{"event":"result","result":{"conversation_id":"conv_agy_001","status":"SUCCESS","response":"{\\"summary\\":\\"looks good\\",\\"findings\\":[]}","structured_output":{"summary":"looks good","findings":[]},"duration_seconds":3.2,"num_turns":1,"usage":{"input_tokens":1800,"output_tokens":310,"thinking_tokens":120,"cache_read_tokens":500,"total_tokens":2110}}}',
]
_AGY_ERROR = [
    '{"event":"init","conversation_id":"conv_agy_err","init":{"cwd":"/repo"}}',
    '{"event":"result","result":{"conversation_id":"conv_agy_err","status":"ERROR","response":"","error":"authentication required: please sign in with agy","usage":{"input_tokens":0,"output_tokens":0}}}',
]
_AGY_RESUME = [
    '{"event":"init","conversation_id":"conv_agy_001","init":{"cwd":"/repo"}}',
    '{"event":"result","result":{"conversation_id":"conv_agy_001","status":"SUCCESS","response":"# Revised PRD\\n\\n- REQ-001\\n- AC-001: Verified","usage":{"input_tokens":2400,"output_tokens":420}}}',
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

    agy_adapter = AgyAdapter()
    agy_plan = agy_adapter.build_plan(delegation, tmp_path / "agy_tmp")
    try:
        assert "--add-dir" in agy_plan.args and str(img_dir.resolve()) in agy_plan.args
    finally:
        agy_adapter.cleanup_plan(agy_plan)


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


def test_agy_replay_readonly_hook_cleanup_and_config(tmp_path: Path) -> None:
    from agentforge.config.roles import RoleResolver
    from agentforge.config.schema import AgentDefaultsConfig, AgentForgeConfig, RoleConfig

    assert isinstance(get_adapter("agy"), AgyAdapter)
    cfg = AgentForgeConfig(
        agent=AgentConfig(
            defaults=AgentDefaultsConfig(cli="agy"),
            roles={"reviewer": RoleConfig(cli="agy")},
        )
    )
    assert RoleResolver(cfg).resolve("reviewer").cli == "agy"

    adapter = AgyAdapter()
    ws = tmp_path / "ro_ws"
    ws.mkdir()

    plan, events, sid, structured, _, usage = _replay(adapter, _AGY_NORMAL, ws)
    try:
        assert sid == "conv_agy_001"
        assert structured == {"summary": "looks good", "findings": []}
        assert usage is not None and (usage.input_tokens, usage.output_tokens, usage.cost_usd) == (1800, 310, None)
        assert any(e.progress_text and "Tool read_file" in e.progress_text for e in events)
        assert "--input-format" in plan.args and "stream-json" in plan.args
        assert "--output-format" in plan.args and "--disable-slash-commands" in plan.args
        assert "--settings" in plan.args
        settings_path = Path(plan.args[plan.args.index("--settings") + 1])
        settings_data = json.loads(settings_path.read_text(encoding="utf-8"))
        assert "write_file(*)" in settings_data["permissions"]["deny"]
        assert "command(*)" in settings_data["permissions"]["deny"]
        assert "mcp(*)" in settings_data["permissions"]["deny"]
        assert "--mode" in plan.args and "plan" in plan.args
        assert "--dangerously-skip-permissions" not in plan.args
        assert "--json-schema" in plan.args and plan.schema_file is not None and plan.schema_file.is_file()

        stdin_obj = json.loads(plan.stdin_text.strip())
        assert stdin_obj == {"event": "user", "message": {"content": "Review code"}}

        hooks_file = ws / ".agents" / "hooks.json"
        assert hooks_file.is_file()
        hooks_data = json.loads(hooks_file.read_text(encoding="utf-8"))
        guard = hooks_data["__agentforge_readonly_guard__"]
        matcher = guard["PreToolUse"][0]["matcher"]
        assert "write_file" in matcher and "run_command" in matcher and "call_mcp_tool" in matcher
    finally:
        adapter.cleanup_plan(plan)

    # Read-only workspace must be completely restored with no leftover .agents dir
    assert not (ws / ".agents").exists()

    # Pre-existing .agents/hooks.json must be preserved byte-for-byte after cleanup
    existing_hooks_dir = ws / ".agents"
    existing_hooks_dir.mkdir()
    existing_hooks_file = existing_hooks_dir / "hooks.json"
    original_content = '{"user-hook": {"enabled": true}}\n'
    existing_hooks_file.write_text(original_content, encoding="utf-8")

    plan2, err_events, err_sid, _, _, _ = _replay(adapter, _AGY_ERROR, ws)
    try:
        assert err_sid == "conv_agy_err"
        assert any(e.error_text and "authentication required" in e.error_text for e in err_events)
        merged = json.loads(existing_hooks_file.read_text(encoding="utf-8"))
        assert "user-hook" in merged and "__agentforge_readonly_guard__" in merged
    finally:
        adapter.cleanup_plan(plan2)
    assert existing_hooks_file.read_text(encoding="utf-8") == original_content

    # Resume + workspace_write mode: no hooks injected, auto-approve enabled, --conversation passed
    write_ws = tmp_path / "write_ws"
    write_ws.mkdir()
    write_plan = adapter.build_plan(
        TaskDelegation(
            run_id="run_agy_w",
            cycle=1,
            step_key="S2-Task:TASK-001",
            mode="workspace_write",
            objective="Implement",
            prompt="Implement feature",
            workspace_path=write_ws,
            workspace_commit_sha="b" * 40,
            output_dir=write_ws,
            session_id_to_resume="conv_agy_001",
        ),
        tmp_path / "agy_write_tmp",
    )
    assert write_plan.session_resumed is True
    assert "--conversation" in write_plan.args and "conv_agy_001" in write_plan.args
    assert "--settings" in write_plan.args
    write_settings = json.loads(Path(write_plan.args[write_plan.args.index("--settings") + 1]).read_text(encoding="utf-8"))
    assert write_settings["permissions"]["deny"] == ["mcp(*)"]
    assert "--dangerously-skip-permissions" in write_plan.args
    assert "--mode" not in write_plan.args
    assert not (write_ws / ".agents").exists()

    # Unknown events ignored and >64KB single-line payload preserved
    huge_payload = "y" * 120_000
    unknown_and_huge = [
        json.dumps({"event": "init", "conversation_id": "conv_huge"}),
        json.dumps({"event": "future_telemetry_event", "payload": {"k": 1}}),
        json.dumps({"event": "result", "result": {"conversation_id": "conv_huge", "status": "SUCCESS", "response": huge_payload}}),
    ]
    plan3, _, huge_sid, _, huge_text, _ = _replay(adapter, unknown_and_huge, ws)
    adapter.cleanup_plan(plan3)
    assert huge_sid == "conv_huge" and len(huge_text) == 120_000

    # Resume replay parses response and token telemetry
    res_events = [ev for line in _AGY_RESUME if (ev := adapter.parse_line(line)) is not None]
    _, res_text, res_usage = adapter.finalize_output(write_plan, res_events)
    assert "REQ-001" in res_text
    assert res_usage is not None and (res_usage.input_tokens, res_usage.output_tokens) == (2400, 420)


async def test_agy_detect_capabilities_auth_and_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeProc:
        pid = 0

        def __init__(self, rc: int, out: bytes = b"", err: bytes = b"") -> None:
            self.returncode = rc
            self._out = out
            self._err = err

        async def communicate(self) -> tuple[bytes, bytes]:
            return self._out, self._err

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(AgyAdapter, "_has_local_oauth_token", staticmethod(lambda: False))
    monkeypatch.setattr("agentforge.kernel.process.shutil.which", lambda _, **kwargs: None)
    missing = await AgyAdapter().detect_capabilities()
    assert missing.installed is False and missing.read_only_enforced is False

    monkeypatch.setattr("agentforge.kernel.process.shutil.which", lambda _, **kwargs: str(tmp_path / "agy.exe"))

    async def _fake_exec(*args: str, **_: object) -> _FakeProc:
        sub = args[1:]
        if sub == ("--version",):
            return _FakeProc(0, b"agy 1.5.24\n")
        if sub == ("usage", "--json"):
            return _FakeProc(0, b'{"quotas":[]}\n')
        if sub == ("--help",):
            return _FakeProc(0, b"--input-format --output-format --json-schema --conversation --mode --settings\n")
        return _FakeProc(1, b"", b"unexpected")

    monkeypatch.setattr("agentforge.adapters.agy.asyncio.create_subprocess_exec", _fake_exec)
    monkeypatch.setattr("agentforge.kernel.process.spawn", _fake_exec)
    ready = await AgyAdapter().detect_capabilities()
    assert ready.installed is True
    assert ready.cli_version == "agy 1.5.24"
    assert ready.authenticated is True
    assert ready.read_only_enforced is True
    assert ready.structured_output is True
    assert ready.session_resume is True
    assert ready.stream_progress is True

    # Fallback to `agy models` when `agy usage` is unknown on older CLI versions
    async def _fake_exec_fallback(*args: str, **_: object) -> _FakeProc:
        sub = args[1:]
        if sub == ("--version",):
            return _FakeProc(0, b"agy 1.5.10\n")
        if sub == ("usage", "--json"):
            return _FakeProc(1, b"", b"unknown command \"usage\"\n")
        if sub == ("models",):
            return _FakeProc(1, b"", b"authentication required\n")
        if sub == ("--help",):
            return _FakeProc(0, b"--input-format --output-format --json-schema --conversation --settings\n")
        return _FakeProc(1)

    monkeypatch.setattr("agentforge.adapters.agy.asyncio.create_subprocess_exec", _fake_exec_fallback)
    monkeypatch.setattr("agentforge.kernel.process.spawn", _fake_exec_fallback)
    unauth = await AgyAdapter().detect_capabilities()
    assert unauth.installed is True
    assert unauth.authenticated is False
    assert "authentication required" in unauth.auth_detail


async def test_agy_auth_timeout_reaps_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    class _HangingProbe:
        pid = 12345
        killed = False
        drained = False

        async def communicate(self) -> tuple[bytes, bytes]:
            if not self.killed:
                await asyncio.Event().wait()
            self.drained = True
            return b"", b""

    probe = _HangingProbe()

    async def _spawn(*argv: str, **_: object) -> _HangingProbe:
        assert argv == ("agy", "usage", "--json")
        return probe

    def _signal_group(pid: int, *, force: bool) -> None:
        assert pid == probe.pid and force
        probe.killed = True

    monkeypatch.setattr("agentforge.kernel.process.spawn", _spawn)
    monkeypatch.setattr("agentforge.kernel.process.signal_group", _signal_group)
    monkeypatch.setattr("agentforge.adapters.agy._AUTH_PROBE_TIMEOUT_SEC", 0)

    authenticated, detail = await asyncio.wait_for(AgyAdapter()._probe_auth(["agy"]), timeout=1)
    assert not authenticated
    assert "认证检查超时" in detail
    assert probe.killed and probe.drained


async def test_runner_invokes_agy_readonly_hook_and_cleans_up(tmp_path: Path) -> None:
    import subprocess

    from agentforge.adapters.base import ExitReason
    from agentforge.adapters.runner import InvocationRunner
    from agentforge.kernel.store import SqliteStateStore

    ws = tmp_path / "ws"
    ws.mkdir()
    hook_seen = tmp_path / "hook_seen.txt"

    fake_agy = tmp_path / "fake_agy"
    fake_agy.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  --version) echo 'agy 1.5.24'; exit 0 ;;\n"
        "  usage) echo '{\"quotas\":[]}'; exit 0 ;;\n"
        "  --help) echo '--input-format --output-format --json-schema --conversation --mode --settings'; exit 0 ;;\n"
        "esac\n"
        'read -r stdin_line\n'
        f'if [ -f "{ws}/.agents/hooks.json" ]; then cp "{ws}/.agents/hooks.json" "{hook_seen}"; fi\n'
        'echo \'{"event":"init","conversation_id":"conv_live_mock"}\'\n'
        'echo \'{"event":"step_update","step_update":{"conversation_id":"conv_live_mock","step_index":1,"state":"DONE","step_type":"tool","tool_name":"read_file"}}\'\n'
        'echo \'{"event":"result","result":{"conversation_id":"conv_live_mock","status":"SUCCESS","response":"{\\"summary\\":\\"ok\\"}","structured_output":{"summary":"ok"},"usage":{"input_tokens":500,"output_tokens":80}}}\'\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    store = SqliteStateStore(tmp_path / "state.db")
    runner = InvocationRunner(store=store, state_root=tmp_path / "state", run_slug="slug_agy")
    adapter = AgyAdapter(binary=str(fake_agy))
    res = await runner.invoke(
        adapter,
        TaskDelegation(
            run_id="run_agy_runner",
            cycle=1,
            step_key="S3-CR",
            mode="read_only",
            objective="Read-only check",
            prompt="Inspect repository",
            workspace_path=ws,
            workspace_commit_sha="a" * 40,
            output_dir=ws,
            output_schema={
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
                "additionalProperties": False,
            },
        ),
    )

    assert res.record.exit_reason == ExitReason.SUCCEEDED
    assert res.record.session_id == "conv_live_mock"
    assert res.structured_output == {"summary": "ok"}
    assert res.record.usage is not None
    assert (res.record.usage.input_tokens, res.record.usage.output_tokens) == (500, 80)
    # Hook existed during execution and was completely cleaned up before returning
    assert hook_seen.is_file()
    assert not (ws / ".agents").exists()

    # Verify the generated hook command itself returns a valid deny JSON payload
    plan = adapter.build_plan(
        TaskDelegation(
            run_id="run_agy_hook",
            cycle=1,
            step_key="S3-CR",
            mode="read_only",
            objective="Hook test",
            prompt="Inspect",
            workspace_path=ws,
            workspace_commit_sha="a" * 40,
            output_dir=ws,
        ),
        tmp_path / "hook_tmp",
    )
    try:
        hook_cfg = json.loads((ws / ".agents" / "hooks.json").read_text(encoding="utf-8"))
        cmd = hook_cfg["__agentforge_readonly_guard__"]["PreToolUse"][0]["hooks"][0]["command"]
        proc = subprocess.run(cmd, shell=True, check=True, capture_output=True, text=True)
        payload = json.loads(proc.stdout.strip())
        assert payload["decision"] == "deny"
    finally:
        adapter.cleanup_plan(plan)
    assert not (ws / ".agents").exists()




