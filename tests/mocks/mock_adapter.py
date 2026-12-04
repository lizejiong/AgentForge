"""Subprocess-backed MockAgentAdapter for realistic end-to-end integration tests."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from agentforge.adapters.base import (
    AdapterPlan,
    AgentAdapter,
    CapabilityMatrix,
    ParsedEvent,
    TaskDelegation,
    UsageTelemetry,
)


@dataclass
class MockResponse:
    structured_output: dict[str, Any] | None = None
    text_output: str = ""
    exit_code: int = 0
    session_id: str = "mock_sess_001"
    files_to_write: dict[str, str] = field(default_factory=dict)
    delay_sec: float = 0.0
    custom_python_code: str | None = None
    cost_usd: float = 0.01


class MockAgentAdapter(AgentAdapter):
    """Spawns a real Python subprocess via InvocationRunner to test real PGIDs, streaming, and cancellation."""

    def __init__(
        self,
        cli_name: str = "claude-code",
        handler: Callable[[TaskDelegation], MockResponse] | None = None,
        read_only_enforced: bool = True,
    ) -> None:
        self.cli_name = cli_name
        self.handler = handler
        self.read_only_enforced = read_only_enforced
        self.invocations: list[TaskDelegation] = []

    async def detect_capabilities(self) -> CapabilityMatrix:
        return CapabilityMatrix(
            cli_name=self.cli_name,
            cli_version="mock-1.0.0",
            installed=True,
            authenticated=True,
            auth_detail="mock-auth",
            read_only_enforced=self.read_only_enforced,
            structured_output=True,
            session_resume=True,
            stream_progress=True,
            cost_telemetry=True,
        )

    def build_plan(self, delegation: TaskDelegation, work_tmp_dir: Path) -> AdapterPlan:
        self.invocations.append(delegation)
        resp = self.handler(delegation) if self.handler else MockResponse()

        spec_file = work_tmp_dir / "mock_spec.json"
        spec_file.write_text(
            json.dumps(
                {
                    "structured_output": resp.structured_output,
                    "text_output": resp.text_output,
                    "exit_code": resp.exit_code,
                    "session_id": resp.session_id,
                    "files_to_write": resp.files_to_write,
                    "delay_sec": resp.delay_sec,
                    "custom_python_code": resp.custom_python_code,
                    "cost_usd": resp.cost_usd,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        runner_script = work_tmp_dir / "mock_worker.py"
        runner_script.write_text(
            """import json, pathlib, sys, time
spec = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))
print(json.dumps({"type": "init", "session_id": spec["session_id"]}), flush=True)
if spec.get("delay_sec"):
    time.sleep(spec["delay_sec"])
if spec.get("custom_python_code"):
    exec(spec["custom_python_code"], {"cwd": pathlib.Path.cwd()})
for rel, content in (spec.get("files_to_write") or {}).items():
    p = pathlib.Path(rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding='utf-8')
print(json.dumps({
    "type": "result",
    "session_id": spec["session_id"],
    "structured_output": spec.get("structured_output"),
    "text_output": spec.get("text_output", ""),
    "cost_usd": spec.get("cost_usd", 0.01),
    "is_error": spec.get("exit_code", 0) != 0,
}), flush=True)
sys.exit(spec.get("exit_code", 0))
""",
            encoding="utf-8",
        )

        return AdapterPlan(
            program=sys.executable,
            args=[str(runner_script), str(spec_file)],
            stdin_text=delegation.prompt,
            session_resumed=bool(delegation.session_id_to_resume),
        )

    def parse_line(self, line: str) -> ParsedEvent | None:
        raw = line.strip()
        if not raw.startswith("{"):
            return None
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if obj.get("type") == "init":
            return ParsedEvent(event_type="init", session_id=obj.get("session_id"))
        if obj.get("type") == "result":
            return ParsedEvent(
                event_type="result",
                session_id=obj.get("session_id"),
                structured_output=obj.get("structured_output"),
                text_output=obj.get("text_output"),
                usage=UsageTelemetry(input_tokens=100, output_tokens=50, cost_usd=obj.get("cost_usd")),
                is_final=True,
                error_text=obj.get("text_output") if obj.get("is_error") else None,
            )
        return None
