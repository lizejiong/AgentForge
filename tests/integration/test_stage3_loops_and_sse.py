"""Integration tests for Stage 3 CR fix/re-review loop, Major waivers, cross-stage rollbacks, and cross-process SSE with Last-Event-ID."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
import yaml
from fastapi.testclient import TestClient

from agentforge.config.loader import load_config, save_config
from agentforge.contracts.base import ArtifactHeader
from agentforge.contracts.verify import AcceptanceReportArtifact, FindingItem, FindingsArtifact
from agentforge.control.controller import WorkflowController
from agentforge.control.models import RunRequest
from agentforge.kernel.artifacts import ArtifactManager
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.redactor import REDACTED
from agentforge.kernel.store import EventLog
from agentforge.server.app import create_app
from agentforge.server.sse import stream_run_events
from tests.integration.helpers import init_sample_git_repo
from tests.mocks.mock_adapter import MockAgentAdapter, MockResponse


@pytest.mark.asyncio
async def test_stage3_cr_fix_rereview_loop_and_major_waiver_rules(tmp_path: Path) -> None:
    """Verify:
    1. S3-CR emits Critical FND-001 + Minor FND-002 -> S3-Fix:r1 fixes in worktree -> S3-ReReview:r1
       verifies ONLY the fix diff and closes FND-001 -> acceptance report binds submitted -> fix_trail -> verified_commit_sha.
    2. Major waiver works in standard mode, rejected for Blocker, and rejected in auto mode.
    """
    repo = init_sample_git_repo(tmp_path)
    rereview_prompts: list[str] = []

    def _handler(d):
        if d.step_key == "S3-CR":
            return MockResponse(
                structured_output={
                    "summary": "发现 1 个 Critical 缺陷与 1 个 Minor 建议",
                    "findings": [
                        {
                            "id": "FND-001",
                            "severity": "Critical",
                            "file": "src/orders.py",
                            "line": 2,
                            "title": "未校验订单金额非负",
                            "description": "create_order 未校验 amount > 0",
                            "suggestion": "增加 amount <= 0 时抛出 ValueError",
                            "root_cause": "IMPLEMENTATION_DEFECT",
                            "status": "open",
                        },
                        {
                            "id": "FND-002",
                            "severity": "Minor",
                            "file": "src/orders.py",
                            "line": 1,
                            "title": "补充函数文档注释",
                            "description": "建议增加 docstring",
                            "suggestion": "添加简洁中文注释",
                            "root_cause": "IMPLEMENTATION_DEFECT",
                            "status": "open",
                        },
                    ],
                }
            )
        if d.step_key == "S3-Fix:r1":
            return MockResponse(
                files_to_write={
                    "src/orders.py": (
                        "def create_order(amount: int) -> dict:\n"
                        "    if amount <= 0:\n"
                        "        raise ValueError('amount must be positive')\n"
                        "    return {'amount': amount, 'status': 'paid'}\n"
                    )
                }
            )
        if d.step_key == "S3-ReReview:r1":
            rereview_prompts.append(d.prompt)
            return MockResponse(
                structured_output={
                    "summary": "FND-001 已彻底修复",
                    "results": [{"finding_id": "FND-001", "closed": True, "comment": "已补充金额校验"}],
                    "new_findings": [],
                }
            )
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse(
                files_to_write={
                    "tests/test_orders_validation.py": (
                        "import pytest\n"
                        "from src.orders import create_order\n\n"
                        "def test_reject_non_positive_amount():\n"
                        "    with pytest.raises(ValueError):\n"
                        "        create_order(0)\n"
                    )
                }
            )
        return MockResponse()

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_handler),
    )
    run = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="verify",
            hitl_mode="auto",
            slug_hint="cr-fix-loop",
        )
    )
    final = await ctrl.execute_run(run.run_id)
    assert final.status == "COMPLETED"
    assert len(rereview_prompts) == 1
    assert "amount <= 0" in rereview_prompts[0]

    # Verify findings statuses and acceptance report fix_trail + submitted != verified
    findings_art = FindingsArtifact.model_validate(
        yaml.safe_load(ctrl.get_artifact(run.run_id, "verify/findings.yaml").content)
    )
    f1 = next(f for f in findings_art.findings if f.id == "FND-001")
    f2 = next(f for f in findings_art.findings if f.id == "FND-002")
    assert f1.status == "verified" and f1.verified_in_round == 1 and f1.fixed_in_commit
    assert f2.status == "open"  # Minor does not block

    acc = AcceptanceReportArtifact.model_validate(
        yaml.safe_load(ctrl.get_artifact(run.run_id, "verify/acceptance-report.yaml").content)
    )
    assert acc.passed is True
    assert acc.submitted_commit_sha != acc.verified_commit_sha
    assert any(fx.kind == "fix-squash" and fx.rereview_passed is True and "FND-001" in fx.finding_ids for fx in acc.fix_trail)

    # Part B: Waiver policy tests (auto mode disallowed; standard mode allows Major, rejects Blocker)
    assert ctrl.waive_finding(run.run_id, "FND-001", "try in auto").ok is False

    run_std = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="verify",
            hitl_mode="standard",
            slug_hint="waiver-test",
        )
    )
    integ_std = GitManager(repo).integration_dir(run_std.run_slug)
    am = ArtifactManager(integ_std, run_std.run_slug)
    am.write_yaml(
        "verify",
        "findings.yaml",
        FindingsArtifact(
            header=ArtifactHeader(
                artifact_id="FND-1",
                artifact_type="findings",
                run_id=run_std.run_id,
                stage="stage3",
                producer="agent:codex:S3-CR",
            ),
            summary="Two findings",
            findings=[
                FindingItem(id="FND-010", severity="Major", file="src/orders.py", title="Major issue", description="d"),
                FindingItem(id="FND-011", severity="Blocker", file="src/orders.py", title="Blocker issue", description="d"),
            ],
        ),
    )

    app = create_app(ctrl, port=8765, session_token="tok")
    client = TestClient(app)

    # Structured GET /findings returns both items
    f_resp = client.get(f"/api/runs/{run_std.run_id}/findings")
    assert f_resp.status_code == 200
    assert len(f_resp.json()["findings"]) == 2

    # Waiving Major in standard mode succeeds
    ok_waive = client.post(
        f"/api/runs/{run_std.run_id}/findings/FND-010/waive",
        json={"waiver_reason": "后续独立重构单处理"},
        headers={"X-AF-Token": "tok"},
    )
    assert ok_waive.status_code == 200
    refreshed = client.get(f"/api/runs/{run_std.run_id}/findings").json()["findings"]
    assert refreshed[0]["status"] == "waived"
    assert refreshed[0]["waiver_reason"] == "后续独立重构单处理"

    # Waiving Blocker is rejected (HTTP 400)
    bad_waive = client.post(
        f"/api/runs/{run_std.run_id}/findings/FND-011/waive",
        json={"waiver_reason": "cannot waive blocker"},
        headers={"X-AF-Token": "tok"},
    )
    assert bad_waive.status_code == 400


@pytest.mark.asyncio
async def test_cross_stage_rollback_increments_cycle_and_enforces_cap(tmp_path: Path) -> None:
    """Verify:
    1. Stage 3 DESIGN_OR_PLAN_DEFECT rolls back to Stage 2 (cycle 1 -> 2, cross_stage_rollbacks=1),
       preserves cycle 1 code, executes incremental TASK-002, and passes on cycle 2.
    2. Exceeding max_cross_stage_rollbacks trips circuit breaker into ESCALATED.
    """
    repo = init_sample_git_repo(tmp_path)
    cfg = load_config(repo)
    cfg.guardrails.max_cross_stage_rollbacks = 1
    save_config(repo, cfg)

    def _rollback_once_handler(d):
        if d.step_key == "S2-Plan":
            if d.cycle == 1:
                return MockResponse(
                    structured_output={
                        "summary": "Cycle 1 plan",
                        "acceptance_criteria": [{"id": "AC-001", "description": "支持折扣计算", "required": True}],
                        "tasks": [
                            {
                                "id": "TASK-001",
                                "title": "基础折扣函数",
                                "objective": "写 src/discount.py",
                                "ac_refs": ["AC-001"],
                                "expected_files": ["src/discount.py"],
                                "depends_on": [],
                            }
                        ],
                    }
                )
            return MockResponse(
                structured_output={
                    "summary": "Cycle 2 incremental plan",
                    "acceptance_criteria": [{"id": "AC-001", "description": "支持折扣计算", "required": True}],
                    "tasks": [
                        {
                            "id": "TASK-002",
                            "title": "补充折扣策略契约",
                            "objective": "增强 src/discount.py",
                            "ac_refs": ["AC-001"],
                            "expected_files": ["src/discount.py"],
                            "depends_on": [],
                        }
                    ],
                }
            )
        if d.step_key == "S2-Task:TASK-001":
            return MockResponse(files_to_write={"src/discount.py": "def apply_discount(p: int) -> int:\n    return p - 10\n"})
        if d.step_key == "S2-Task:TASK-002":
            return MockResponse(
                files_to_write={
                    "src/discount.py": "def apply_discount(p: int, pct: int = 10) -> int:\n    return max(0, p * (100 - pct) // 100)\n"
                }
            )
        if d.step_key == "S3-CR":
            if d.cycle == 1:
                return MockResponse(
                    structured_output={
                        "summary": "接口契约设计缺陷，需回退补设计",
                        "findings": [
                            {
                                "id": "FND-001",
                                "severity": "Blocker",
                                "file": "src/discount.py",
                                "title": "折扣接口不支持百分比参数",
                                "description": "固定减 10 不满足设计扩展性",
                                "suggestion": "改为百分比参数",
                                "root_cause": "DESIGN_OR_PLAN_DEFECT",
                            }
                        ],
                    }
                )
            return MockResponse(structured_output={"summary": "Cycle 2 LGTM", "findings": []})
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse(
                files_to_write={
                    "tests/test_discount.py": (
                        "from src.discount import apply_discount\n\n"
                        "def test_apply_discount_pct():\n"
                        "    assert apply_discount(200, 10) == 180\n"
                    )
                }
            )
        if d.step_key == "S3-Audit":
            return MockResponse(
                structured_output={
                    "summary": "验收通过",
                    "verdicts": [
                        {
                            "ac_id": "AC-001",
                            "required": True,
                            "status": "Verified",
                            "evidence_case_ids": ["test_apply_discount_pct"],
                            "rationale": "由 test_apply_discount_pct 验证通过",
                        }
                    ],
                }
            )
        return MockResponse()

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_rollback_once_handler),
    )
    run = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="manual",
            hitl_mode="auto",
            manual_spec_text="# Spec\nDiscount feature",
            slug_hint="rb-ok",
        )
    )
    final = await ctrl.execute_run(run.run_id)
    assert final.status == "COMPLETED"
    assert final.current_cycle == 2
    assert final.cross_stage_rollbacks == 1

    # Part B: Always returning DESIGN_OR_PLAN_DEFECT exceeds max_cross_stage_rollbacks=1 -> ESCALATED!
    def _infinite_rollback_handler(d):
        if d.step_key == "S3-CR":
            return MockResponse(
                structured_output={
                    "summary": "Always design defect",
                    "findings": [
                        {
                            "id": "FND-999",
                            "severity": "Blocker",
                            "file": "src/discount.py",
                            "title": "Design defect",
                            "description": "Still broken",
                            "root_cause": "DESIGN_OR_PLAN_DEFECT",
                        }
                    ],
                }
            )
        return _rollback_once_handler(d)

    ctrl2 = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_infinite_rollback_handler),
    )
    run2 = ctrl2.create_run(
        RunRequest(
            project_id=ctrl2.default_project.project_id,
            entry_mode="manual",
            hitl_mode="auto",
            manual_spec_text="# Spec\nCap test",
            slug_hint="rb-cap",
        )
    )
    final2 = await ctrl2.execute_run(run2.run_id)
    assert final2.status == "ESCALATED"
    assert final2.cross_stage_rollbacks == 1
    assert "cap" in str(final2.pause_context.get("message", "")).lower()


@pytest.mark.asyncio
async def test_cross_process_events_sse_last_event_id_redaction_and_clarify_routes(tmp_path: Path) -> None:
    """Verify:
    1. CLI-side EventLog writes are redacted and replayed incrementally via stream_run_events(last_event_id=...).
    2. FastAPI /questions and /clarify routes work seamlessly end-to-end.
    """
    repo = init_sample_git_repo(tmp_path)

    def _clarify_handler(d):
        if d.step_key == "S1-ReqContext":
            return MockResponse(
                text_output=(
                    "# 仓库上下文\nPython 项目\n===QUESTIONS_JSON===\n"
                    '{"questions": [{"id": "Q-1", "question": "退款是否需要支持部分退款？", "blocker": false, "recommended_option": "A", '
                    '"options": [{"key": "A", "label": "仅全额退款", "description": "实现简单"}, {"key": "B", "label": "支持部分退款", "description": "需拆分明细"}]}]}'
                )
            )
        if d.step_key == "S1-PRD":
            return MockResponse(
                text_output=(
                    "# 订单退款功能 PRD\n\n## 目标\n为已支付订单提供幂等、安全的全额退款能力。\n\n"
                    "## 需求与验收标准\n- REQ-001: 支持订单全额退款接口\n- AC-001: 已支付订单退款后状态更新为 refunded\n"
                )
            )
        return MockResponse()

    ctrl = WorkflowController(
        repo_root=repo,
        adapter_factory=lambda name: MockAgentAdapter(cli_name=name, handler=_clarify_handler),
    )
    run = ctrl.create_run(
        RunRequest(
            project_id=ctrl.default_project.project_id,
            entry_mode="design",
            hitl_mode="standard",
            requirement_text="订单退款",
            slug_hint="sse-clarify",
        )
    )
    paused = await ctrl.execute_run(run.run_id)
    assert paused.status == "PAUSED_HITL"
    assert paused.pause_context.get("kind") == "clarify"

    # Cross-process EventLog write with a secret -> SSE stream starting after seq 1 replays ONLY newer redacted events!
    engine = ctrl._engine_for_run(paused)
    ev_path = engine.event_log_path(paused.run_slug)
    cli_log = EventLog(ev_path, run_id=run.run_id)
    e_secret = cli_log.append("cli.debug", payload={"note": "Authorization: Bearer super_secret_token_123456789012345"})
    e_tail = cli_log.append("cli.heartbeat", payload={"ok": True})

    chunks: list[str] = []
    gen = stream_run_events(ev_path, run_id=run.run_id, last_event_id=e_secret.seq - 1, poll_interval_sec=0.01)
    async for chunk in gen:
        chunks.append(chunk)
        if len(chunks) >= 2:
            break
    await gen.aclose()

    assert len(chunks) == 2
    assert f"id: {e_secret.seq}\n" in chunks[0]
    assert "event: cli.debug\n" in chunks[0]
    assert REDACTED in chunks[0]
    assert "super_secret_token" not in chunks[0]
    assert f"id: {e_tail.seq}\n" in chunks[1]

    # Multiple writers have independent EventLog instances and must share one cursor namespace.
    writers = 8
    barrier = Barrier(writers)

    def append_concurrently(index: int) -> int:
        other_log = EventLog(ev_path, run_id=run.run_id)
        barrier.wait()
        return other_log.append("cli.heartbeat", payload={"index": index}).seq

    with ThreadPoolExecutor(max_workers=writers) as executor:
        sequences = sorted(executor.map(append_concurrently, range(writers)))
    assert sequences == list(range(e_tail.seq + 1, e_tail.seq + writers + 1))

    browser_stream = stream_run_events(
        ev_path, run_id=run.run_id, last_event_id=e_secret.seq, event_name="run.event"
    )
    browser_message = await anext(browser_stream)
    await browser_stream.aclose()
    assert f"id: {e_tail.seq}\nevent: run.event\n" in browser_message
    assert '"event_type": "cli.heartbeat"' in browser_message
    assert any(entry.event_type == "step.updated" for entry in cli_log.read_since())

    # FastAPI structured GET /questions + POST /clarify -> resumes into S1-ApprovePRD!
    app = create_app(ctrl, port=8765, session_token="tok-clarify")
    client = TestClient(app)

    q_resp = client.get(f"/api/runs/{run.run_id}/questions")
    assert q_resp.status_code == 200
    qs = q_resp.json()["questions"]
    assert len(qs) == 1 and qs[0]["id"] == "Q-1" and qs[0]["recommended_option"] == "A"

    c_resp = client.post(
        f"/api/runs/{run.run_id}/clarify?sync=true",
        json={"answers": [{"question_id": "Q-1", "selected_option": "A", "rationale": "先做全额退款"}]},
        headers={"X-AF-Token": "tok-clarify"},
    )
    assert c_resp.status_code == 200
    assert c_resp.json()["status"] == "PAUSED_HITL"
    snap = client.get(f"/api/runs/{run.run_id}").json()
    assert snap["current_step"] == "S1-ApprovePRD"
    assert snap["title"] == "订单退款"
    assert snap["planned_stages"] == ["stage1"]
