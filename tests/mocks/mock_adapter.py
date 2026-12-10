"""Subprocess-backed MockAgentAdapter for end-to-end integration tests."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from agentforge.adapters.base import (
    AdapterPlan,
    AgentAdapter,
    CapabilityMatrix,
    ParsedEvent,
    TaskDelegation,
    UsageTelemetry,
)
from agentforge.contracts.impl import AcceptanceCriterion, TaskDAGPayload, TaskItem
from agentforge.contracts.verify import ACVerdict, AuditDraft, FindingsPayload


@dataclass
class MockResponse:
    structured_output: dict[str, Any] | None = None
    text_output: str = ""
    exit_code: int = 0
    session_id: str = "mock_sess_001"
    files_to_write: dict[str, str] = field(default_factory=dict)
    custom_python_code: str | None = None
    cost_usd: float = 0.01


def planned_task(
    task_id: str,
    path: str,
    *,
    ac_refs: tuple[str, ...] = ("AC-001",),
    depends_on: tuple[str, ...] = (),
) -> TaskItem:
    return TaskItem(
        id=task_id,
        title=f"Update {path}",
        objective=f"Update {path}",
        ac_refs=list(ac_refs),
        expected_files=[path],
        depends_on=list(depends_on),
    )


def plan_response(*tasks: TaskItem, ac_ids: tuple[str, ...] = ("AC-001",)) -> MockResponse:
    plan = TaskDAGPayload(
        summary="Implementation plan",
        tasks=list(tasks),
        acceptance_criteria=[AcceptanceCriterion(id=ac, description=f"Verify {ac}") for ac in ac_ids],
    )
    return MockResponse(structured_output=plan.model_dump())


def clean_review() -> MockResponse:
    return MockResponse(structured_output=FindingsPayload(summary="No findings").model_dump())


def passing_audit(test_case: str, *, ac_id: str = "AC-001") -> MockResponse:
    audit = AuditDraft(
        summary="Verified",
        verdicts=[ACVerdict(ac_id=ac_id, status="Verified", evidence_case_ids=[test_case])],
    )
    return MockResponse(structured_output=audit.model_dump())


def triage_response(root_cause: str, summary: str, *, affected_files: list[str] | None = None) -> MockResponse:
    return MockResponse(
        structured_output={
            "root_cause": root_cause,
            "summary": summary,
            "affected_files": affected_files or ["src/orders.py"],
            "failing_tests": ["test_create_order"],
            "recommended_action": summary,
        }
    )


_WORKER_SCRIPT = """import json, pathlib, sys
spec = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))
print(json.dumps({"type": "init", "session_id": spec["session_id"]}), flush=True)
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
"""


class MockAgentAdapter(AgentAdapter):
    """Spawns a real Python subprocess via InvocationRunner to test PGIDs, streaming, and cancellation."""

    def __init__(
        self,
        cli_name: str = "claude-code",
        handler: Callable[[TaskDelegation], MockResponse] | None = None,
    ) -> None:
        self.cli_name = cli_name
        self.handler = handler

    async def detect_capabilities(self) -> CapabilityMatrix:
        return CapabilityMatrix(
            cli_name=self.cli_name,
            cli_version="mock-1.0.0",
            installed=True,
            authenticated=True,
            auth_detail="mock-auth",
            read_only_enforced=True,
            structured_output=True,
            session_resume=True,
            stream_progress=True,
            cost_telemetry=True,
            model_selection=True,
            reasoning_effort=True,
            mcp_scoping=True,
        )

    def build_plan(self, delegation: TaskDelegation, work_tmp_dir: Path) -> AdapterPlan:
        resp = self.handler(delegation) if self.handler else MockResponse()
        spec_file = work_tmp_dir / "mock_spec.json"
        spec_file.write_text(json.dumps(asdict(resp), ensure_ascii=False), encoding="utf-8")
        runner_script = work_tmp_dir / "mock_worker.py"
        runner_script.write_text(_WORKER_SCRIPT, encoding="utf-8")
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
