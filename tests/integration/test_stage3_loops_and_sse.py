"""Integration tests for Stage 3 CR fix/re-review, Major waivers, cross-stage rollback, and SSE/clarify APIs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from agentforge.config.loader import load_config, save_config
from agentforge.contracts.base import ArtifactHeader
from agentforge.contracts.verify import AcceptanceReportArtifact, FindingItem, FindingsArtifact
from agentforge.kernel.artifacts import ArtifactManager
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.redactor import REDACTED
from agentforge.kernel.store import EventLog
from agentforge.server.app import create_app
from agentforge.server.sse import stream_run_events
from tests.integration.helpers import (
    api_client,
    create_run,
    init_sample_git_repo,
    mock_workflow,
    read_run_artifact,
)
from tests.mocks.mock_adapter import (
    MockResponse,
    clean_review,
    passing_audit,
    plan_response,
    planned_task,
)


async def test_stage3_cr_fix_rereview_loop_and_major_waiver_rules(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path)
    rereview_prompts: list[str] = []

    def _handler(d):
        if d.step_key == "S3-CR":
            return MockResponse(
                structured_output={
                    "summary": "1 Critical + 1 Minor",
                    "findings": [
                        {
                            "id": "FND-001",
                            "severity": "Critical",
                            "file": "src/orders.py",
                            "line": 2,
                            "title": "未校验订单金额非负",
                            "description": "amount <= 0 未校验",
                            "suggestion": "抛出 ValueError",
                            "root_cause": "IMPLEMENTATION_DEFECT",
                            "status": "open",
                        },
                        {
                            "id": "FND-002",
                            "severity": "Minor",
                            "file": "src/orders.py",
                            "line": 1,
                            "title": "补充注释",
                            "description": "建议增加 docstring",
                            "suggestion": "添加注释",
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
                        "    if amount <= 0:\n        raise ValueError('amount must be positive')\n"
                        "    return {'amount': amount, 'status': 'paid'}\n"
                    )
                }
            )
        if d.step_key == "S3-ReReview:r1":
            rereview_prompts.append(d.prompt)
            return MockResponse(
                structured_output={
                    "summary": "FND-001 fixed",
                    "results": [{"finding_id": "FND-001", "closed": True, "comment": "ok"}],
                    "new_findings": [],
                }
            )
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse(
                files_to_write={
                    "tests/test_orders_validation.py": (
                        "import pytest\nfrom src.orders import create_order\n\n"
                        "def test_reject_non_positive_amount():\n    with pytest.raises(ValueError):\n        create_order(0)\n"
                    )
                }
            )
        return MockResponse()

    ctrl = mock_workflow(repo, _handler)
    run = create_run(ctrl, "verify", "cr-fix-loop")
    assert (await ctrl.execute_run(run.run_id)).status == "COMPLETED"
    assert len(rereview_prompts) == 1 and "amount <= 0" in rereview_prompts[0]

    findings_art = read_run_artifact(ctrl, run.run_id, "verify/findings.yaml", FindingsArtifact)
    by_id = {f.id: f for f in findings_art.findings}
    assert by_id["FND-001"].status == "verified" and by_id["FND-001"].verified_in_round == 1 and by_id["FND-001"].fixed_in_commit
    assert by_id["FND-002"].status == "open"

    acc = read_run_artifact(ctrl, run.run_id, "verify/acceptance-report.yaml", AcceptanceReportArtifact)
    assert acc.passed is True and acc.submitted_commit_sha != acc.verified_commit_sha
    assert any(fx.kind == "fix-squash" and fx.rereview_passed and "FND-001" in fx.finding_ids for fx in acc.fix_trail)

    # Waiver policy: rejected in auto mode; in standard mode allows Major and rejects Blocker
    assert ctrl.waive_finding(run.run_id, "FND-001", "try in auto").ok is False

    run_std = create_run(ctrl, "verify", "waiver-test", hitl_mode="standard")
    ArtifactManager(GitManager(repo).integration_dir(run_std.run_slug), run_std.run_slug).write_yaml(
        "verify",
        "findings.yaml",
        FindingsArtifact(
            header=ArtifactHeader(artifact_id="FND-1", artifact_type="findings", run_id=run_std.run_id, stage="stage3", producer="agent:codex:S3-CR"),
            summary="Two findings",
            findings=[
                FindingItem(id="FND-010", severity="Major", file="src/orders.py", title="Major", description="d"),
                FindingItem(id="FND-011", severity="Blocker", file="src/orders.py", title="Blocker", description="d"),
            ],
        ),
    )

    app = create_app(ctrl, port=8765, session_token="tok")
    async with api_client(app, "tok") as api:
        assert len((await api.get(f"/api/runs/{run_std.run_id}/findings")).json()["findings"]) == 2
        ok_waive = await api.post(f"/api/runs/{run_std.run_id}/findings/FND-010/waive", json={"waiver_reason": "后续重构处理"})
        assert ok_waive.status_code == 200
        refreshed = (await api.get(f"/api/runs/{run_std.run_id}/findings")).json()["findings"]
        assert refreshed[0]["status"] == "waived" and refreshed[0]["waiver_reason"] == "后续重构处理"
        assert (await api.post(f"/api/runs/{run_std.run_id}/findings/FND-011/waive", json={"waiver_reason": "nope"})).status_code == 400


async def test_cross_stage_rollback_increments_cycle_and_enforces_cap(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path)
    cfg = load_config(repo)
    cfg.guardrails.max_cross_stage_rollbacks = 1
    save_config(repo, cfg)

    design_defect = MockResponse(
        structured_output={
            "summary": "Design defect",
            "findings": [{
                "id": "FND-001",
                "severity": "Blocker",
                "file": "src/discount.py",
                "title": "接口不支持百分比参数",
                "description": "固定减 10 不满足扩展性",
                "root_cause": "DESIGN_OR_PLAN_DEFECT",
            }],
        }
    )

    def _handler(d):
        if d.step_key == "S2-Plan":
            return plan_response(planned_task("TASK-001" if d.cycle == 1 else "TASK-002", "src/discount.py"))
        if d.step_key == "S2-Task:TASK-001":
            return MockResponse(files_to_write={"src/discount.py": "def apply_discount(p: int) -> int:\n    return p - 10\n"})
        if d.step_key == "S2-Task:TASK-002":
            return MockResponse(files_to_write={"src/discount.py": "def apply_discount(p: int, pct: int = 10) -> int:\n    return max(0, p * (100 - pct) // 100)\n"})
        if d.step_key == "S3-CR":
            return design_defect if d.cycle == 1 else clean_review()
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse(
                files_to_write={
                    "tests/test_discount.py": "from src.discount import apply_discount\n\ndef test_apply_discount_pct():\n    assert apply_discount(200, 10) == 180\n"
                }
            )
        if d.step_key == "S3-Audit":
            return passing_audit("test_apply_discount_pct")
        return MockResponse()

    ctrl = mock_workflow(repo, _handler)
    run = create_run(ctrl, "manual", "rb-ok", manual_spec_text="# Spec\nDiscount feature")
    final = await ctrl.execute_run(run.run_id)
    assert (final.status, final.current_cycle, final.cross_stage_rollbacks) == ("COMPLETED", 2, 1)

    # Exceeding max_cross_stage_rollbacks=1 trips the circuit breaker into ESCALATED
    run2 = create_run(ctrl, "manual", "rb-cap", manual_spec_text="# Spec\nCap test")
    ctrl.store.update_run(run2.run_id, cross_stage_rollbacks=1)
    final2 = await ctrl.execute_run(run2.run_id)
    assert final2.status == "ESCALATED" and final2.cross_stage_rollbacks == 1
    assert "cap" in str(final2.pause_context.get("message", "")).lower()


async def test_cross_process_events_sse_last_event_id_redaction_and_clarify_routes(tmp_path: Path) -> None:
    repo = init_sample_git_repo(tmp_path)

    def _clarify_handler(d):
        if d.step_key == "S2-LiteClarify":
            return MockResponse(
                text_output=(
                    '# 仓库上下文\nPython 项目\n===QUESTIONS_JSON===\n'
                    '{"questions": [{"id": "Q-1", "question": "是否支持部分退款？", "blocker": false, "recommended_option": "A", '
                    '"options": [{"key": "A", "label": "仅全额退款", "description": "简单"}, {"key": "B", "label": "部分退款", "description": "拆分"}]}]}'
                )
            )
        if d.step_key == "S2-Plan":
            return plan_response(planned_task("TASK-001", "src/orders.py"))
        if d.step_key == "S2-Task:TASK-001":
            original = (d.workspace_path / "src/orders.py").read_text(encoding="utf-8")
            return MockResponse(files_to_write={"src/orders.py": original + "\ndef refund_full(o):\n    return {**o, 'status': 'refunded'}\n"})
        if d.step_key == "S3-CR":
            return clean_review()
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse(
                files_to_write={
                    "tests/test_refund_full.py": (
                        "from src.orders import create_order, refund_full\n\n"
                        "def test_refund_full():\n    assert refund_full(create_order(10))['status'] == 'refunded'\n"
                    )
                }
            )
        if d.step_key == "S3-Audit":
            return passing_audit("test_refund_full")
        return MockResponse()

    ctrl = mock_workflow(repo, _clarify_handler)
    run = create_run(ctrl, "lite", "sse-clarify", hitl_mode="standard", requirement_text="订单退款")
    paused = await ctrl.execute_run(run.run_id)
    assert paused.status == "PAUSED_HITL" and paused.pause_context.get("kind") == "clarify"

    ev_path = ctrl._engine_for_run(paused).event_log_path(paused.run_slug)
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
    assert f"id: {e_secret.seq}\n" in chunks[0] and "event: cli.debug\n" in chunks[0]
    assert REDACTED in chunks[0] and "super_secret_token" not in chunks[0]
    assert f"id: {e_tail.seq}\n" in chunks[1]

    # Concurrent independent EventLog writers must share monotonic sequence numbering
    writers = 8
    barrier = Barrier(writers)

    def _append(i: int) -> int:
        other = EventLog(ev_path, run_id=run.run_id)
        barrier.wait()
        return other.append("cli.heartbeat", payload={"index": i}).seq

    with ThreadPoolExecutor(max_workers=writers) as pool:
        assert sorted(pool.map(_append, range(writers))) == list(range(e_tail.seq + 1, e_tail.seq + writers + 1))

    browser_stream = stream_run_events(ev_path, run_id=run.run_id, last_event_id=e_secret.seq, event_name="run.event")
    msg = await anext(browser_stream)
    await browser_stream.aclose()
    assert f"id: {e_tail.seq}\nevent: run.event\n" in msg and '"event_type": "cli.heartbeat"' in msg
    assert any(entry.event_type == "step.updated" for entry in cli_log.read_since())

    app = create_app(ctrl, port=8765, session_token="tok-clarify")
    async with api_client(app, "tok-clarify") as api:
        qs = (await api.get(f"/api/runs/{run.run_id}/questions")).json()["questions"]
        assert len(qs) == 1 and qs[0]["id"] == "Q-1" and qs[0]["recommended_option"] == "A"

        c_resp = await api.post(
            f"/api/runs/{run.run_id}/clarify?sync=true",
            json={"answers": [{"question_id": "Q-1", "selected_option": "A", "rationale": "先做全额退款"}]},
        )
        assert c_resp.status_code == 200 and c_resp.json()["status"] == "PAUSED_HITL"
        snap = (await api.get(f"/api/runs/{run.run_id}")).json()
        assert (snap["current_step"], snap["title"], snap["planned_stages"]) == ("S3-FinalApproval", "订单退款", ["stage2", "stage3"])
