"""Integration tests for unified multi-repo requirement delivery, enterprise PRD rendering, and multimodal images."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from agentforge.contracts.spec import SpecBundleArtifact
from agentforge.contracts.verify import AcceptanceReportArtifact
from agentforge.kernel.git_manager import GitManager
from agentforge.requirements.store import RequirementStore
from agentforge.server.app import create_app
from tests.integration.helpers import (
    api_client,
    git_command,
    init_sample_git_repo,
    mock_workflow,
)
from tests.mocks.mock_adapter import (
    MockResponse,
    clean_review,
    passing_audit,
    plan_response,
    planned_task,
)

# Valid minimal 1x1 PNG bytes for multimodal screenshot tests
_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


async def _register_project(api, project_id: str, repos: dict[str, Path]) -> None:
    resp = await api.put(
        "/api/business-projects",
        json={
            "project_id": project_id,
            "name": project_id.title(),
            "repositories": [
                {"repo_id": rid, "path": str(path), "base_ref": "main"} for rid, path in repos.items()
            ],
        },
    )
    assert resp.status_code == 200, resp.text


async def test_requirement_runs_use_unified_prd_images_and_check_observed_commit_matrix(
    tmp_path: Path,
) -> None:
    payment = init_sample_git_repo(tmp_path / "payment")
    orders = init_sample_git_repo(tmp_path / "orders")
    bases = {k: GitManager(p).get_head_sha(p) for k, p in {"payment": payment, "orders": orders}.items()}
    executions: list[str] = []
    fix_dependencies = False
    seen_revision_feedback = False
    invalid_deps = [{"producer": "payment", "consumer": "AC-FLOW"}]

    integration_code = (
        "import json\nfrom pathlib import Path\n"
        "assert set(json.loads(Path('commit-matrix.json').read_text())) == {'payment', 'orders'}\n"
        "for repo in ('payment', 'orders'):\n"
        "    assert 'def refund' in Path(f'repos/{repo}/src/orders.py').read_text()\n"
    )
    plan = {
        "goal": "支持订单发起退款并同步支付渠道与订单状态",
        "non_goals": ["本期不支持多币种退款"],
        "repositories": [
            {"repo_id": "payment", "role": "write", "scope": "Refund payment"},
            {"repo_id": "orders", "role": "write", "scope": "Update order status"},
        ],
        "requirements": [
            {
                "id": "REQ-REFUND",
                "title": "订单退款处理",
                "description": "Process refund and update order status according to screenshot",
                "repo_ids": ["payment", "orders"],
            }
        ],
        "acceptance": [
            {
                "id": "AC-PAYMENT",
                "description": "Payment supports refund",
                "req_ids": ["REQ-REFUND"],
                "repo_ids": ["payment"],
                "scope": "repository",
            },
            {
                "id": "AC-ORDERS",
                "description": "Order reflects refund",
                "req_ids": ["REQ-REFUND"],
                "repo_ids": ["orders"],
                "scope": "repository",
            },
            {
                "id": "AC-FLOW",
                "description": "Both refund implementations exist at tested commits",
                "req_ids": ["REQ-REFUND"],
                "repo_ids": ["payment", "orders"],
                "scope": "integration",
                "command": [sys.executable, "-c", integration_code],
            },
        ],
        "dependencies": [{"producer": "payment", "consumer": "orders"}],
    }

    def reply(d):
        nonlocal seen_revision_feedback
        if d.step_key == "R-Plan":
            assert (d.workspace_path / "repos/payment/src/orders.py").is_file()
            assert not (d.workspace_path / "repos/payment/.git").exists()
            assert "Late refund condition" in (d.workspace_path / "sources/S1.md").read_text(encoding="utf-8")
            # Multimodal image must be exported into workspace AND passed via delegation.image_paths
            assert len(d.image_paths) == 1 and d.image_paths[0].is_file()
            assert d.image_paths[0].read_bytes() == _PNG_1X1
            assert "sources/images/S2.png" in d.prompt
            if "补充退款超时说明" in d.prompt:
                seen_revision_feedback = True
                return MockResponse(
                    structured_output={
                        **plan,
                        "goal": "支持订单发起退款（含 30 天超时限制）",
                        "clarifications": [
                            {
                                "id": "Q-1",
                                "question": "Confirm refund approval",
                                "recommended": "Auto approve under 100",
                                "decision": "",
                            }
                        ],
                    }
                )
            return MockResponse(
                structured_output={
                    **plan,
                    "dependencies": invalid_deps,
                    "clarifications": [
                        {
                            "question": "Confirm refund approval",
                            "recommended": "Auto approve under 100",
                            "decision": "",
                        }
                    ],
                }
            )
        if d.step_key == "R-RepairDependencies":
            assert "payment → AC-FLOW" in d.prompt and "writable repositories" in d.prompt
            return MockResponse(
                structured_output={"dependencies": plan["dependencies"] if fix_dependencies else invalid_deps}
            )
        if d.step_key == "S2-Plan":
            ac_id = "AC-PAYMENT" if "AC-PAYMENT" in d.prompt else "AC-ORDERS"
            assert len(d.image_paths) == 1 and d.image_paths[0].is_file()
            if ac_id == "AC-ORDERS":
                assert d.read_only_dirs, "Dependent repo should receive read-only snapshot dirs"
            executions.append(ac_id)
            return plan_response(planned_task("TASK-001", "src/orders.py", ac_refs=(ac_id,)), ac_ids=())
        if d.step_key == "S2-Task:TASK-001":
            assert len(d.image_paths) == 1 and d.image_paths[0].is_file()
            original = (d.workspace_path / "src/orders.py").read_text(encoding="utf-8")
            return MockResponse(
                files_to_write={
                    "src/orders.py": original + "\ndef refund(order):\n    return {**order, 'status': 'refunded'}\n"
                }
            )
        if d.step_key == "S3-CR":
            return clean_review()
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse(
                files_to_write={
                    "tests/test_refund.py": (
                        "from src.orders import create_order, refund\n\n"
                        "def test_refund_result():\n"
                        "    assert refund(create_order(5))['status'] == 'refunded'\n"
                    )
                }
            )
        if d.step_key == "S3-Audit":
            return passing_audit(
                "test_refund_result", ac_id="AC-PAYMENT" if "AC-PAYMENT" in d.prompt else "AC-ORDERS"
            )
        raise AssertionError(f"Unexpected step {d.step_key}")

    hub = RequirementStore(tmp_path / "hub")
    app = create_app(mock_workflow(payment, reply), session_token="req-tok", requirement_store=hub)
    async with api_client(app, "req-tok") as api:
        await _register_project(api, "sales", {"payment": payment, "orders": orders})
        document = "Refund policy\n\nLate refund condition\nPreserve full context.\n"
        spec = {
            "project_id": "sales",
            "title": "Refund",
            "hitl_mode": "auto",
            "candidates": [{"repo_id": "payment", "role": "write"}, {"repo_id": "orders", "role": "write"}],
        }
        created = await api.post(
            "/api/requirements",
            data={"spec": json.dumps(spec)},
            files=[
                ("files", ("PRD.md", document.encode("utf-8"), "text/markdown")),
                ("files", ("ui-screenshot.png", _PNG_1X1, "image/png")),
            ],
        )
        assert created.status_code == 200, created.text
        record = created.json()["requirement"]
        req = f"/api/requirements/{record['requirement_id']}"
        assert [s["kind"] for s in record["sources"]] == ["text", "image"]
        assert (hub.root / "sources" / record["sources"][0]["sha256"]).read_text() == document
        # Raw image preview endpoint returns the uploaded PNG
        raw_img = await api.get(f"{req}/sources/S2/raw")
        assert raw_img.status_code == 200 and raw_img.headers["content-type"] == "image/png"
        assert raw_img.content == _PNG_1X1
        assert (await api.post(f"{req}/run?sync=true")).status_code == 422

        # Unrepaired invalid dependency fails analysis; repaired dependency succeeds and strips agent command
        failed = await api.post(f"{req}/analyze")
        assert failed.status_code == 422 and "payment → AC-FLOW" in failed.json()["detail"]
        assert (await api.get(req)).json()["requirement"]["plan"] is None

        fix_dependencies = True
        analyzed = await api.post(f"{req}/analyze")
        assert analyzed.status_code == 200, analyzed.text
        body = analyzed.json()
        stored_plan = body["requirement"]["plan"]
        assert stored_plan["acceptance"][2]["command"] is None
        assert stored_plan["dependencies"] == plan["dependencies"]
        assert stored_plan["clarifications"] == [
            {
                "id": "Q-1",
                "category": "ambiguity",
                "conflict_sources": [],
                "question": "Confirm refund approval",
                "recommended": "Auto approve under 100",
                "decision": "",
                "decision_audit": None,
            }
        ]
        # Unified enterprise PRD markdown is rendered deterministically
        assert "## 1. 背景与目标" in body["prd_markdown"]
        assert "## 5. 验收标准" in body["prd_markdown"]
        assert "ui-screenshot.png" in body["prd_markdown"]

        # Conversational PRD revision with feedback
        revised_draft = await api.post(f"{req}/analyze", json={"feedback": "补充退款超时说明"})
        assert revised_draft.status_code == 200, revised_draft.text
        assert seen_revision_feedback
        assert "30 天超时限制" in revised_draft.json()["prd_markdown"]

        git_command(payment, "commit", "--allow-empty", "-m", "advance main independently")
        assert (await api.post(f"{req}/approve", json=plan)).status_code == 422
        confirmed = await api.post(
            f"{req}/clarifications/Q-1/confirm", json={"decision": "Auto approve under 100"},
        )
        assert confirmed.status_code == 200, confirmed.text
        assert (await api.post(f"{req}/approve", json=plan)).status_code == 200
        dispatched = await api.post(f"{req}/run?sync=true")
        assert dispatched.status_code == 200, dispatched.text
        status = dispatched.json()
        assert status["status"] == "integration" and executions == ["AC-PAYMENT", "AC-ORDERS"]

        for repo in status["repositories"]:
            run_id = repo["run_id"]
            snap = (await api.get(f"/api/runs/{run_id}")).json()
            assert snap["planned_stages"] == ["stage2", "stage3"] and snap["base_commit_sha"] == bases[repo["repo_id"]]
            bundle = SpecBundleArtifact.model_validate(
                yaml.safe_load((await api.get(f"/api/runs/{run_id}/artifacts/spec/spec-bundle.yaml")).json()["content"])
            )
            assert bundle.required_acs == [f"AC-{repo['repo_id'].upper()}"]
            ctx_md = (await api.get(f"/api/runs/{run_id}/artifacts/spec/context.md")).json()["content"]
            assert "Late refund condition" in ctx_md
            assert "S2.png" in ctx_md

        # Integration check + external evidence + idempotent re-run
        expected = status["integration"][0]["expected_versions"]
        assert (
            await api.post(
                f"{req}/evidence", json={"ac_id": "AC-FLOW", "versions": bases, "passed": True, "details": "Wrong"}
            )
        ).status_code == 422
        assert (await api.post(f"{req}/checks/AC-FLOW")).json()["status"] == "accepted"
        recorded = await api.post(
            f"{req}/evidence", json={"ac_id": "AC-FLOW", "versions": expected, "passed": True, "details": "OK"}
        )
        assert recorded.status_code == 200 and recorded.json()["integration"][0]["evidence"]["origin"] == "external"
        revisited = await api.post(f"{req}/run?sync=true")
        assert revisited.json()["requirement"]["run_ids"] == status["requirement"]["run_ids"]
        assert executions == ["AC-PAYMENT", "AC-ORDERS"]

        # Mutating orders worktree invalidates integration evidence -> reverify -> retest -> revise
        order_slug = (await api.get(f"/api/runs/{status['requirement']['run_ids']['orders']}")).json()["run_slug"]
        order_wt = GitManager(orders).integration_dir(order_slug)
        (order_wt / "src" / "followup.py").write_text("FOLLOWUP = True\n", encoding="utf-8")
        GitManager(orders).commit_all(order_wt, "Refresh refund", paths=["src/followup.py"])

        stale = (await api.get(req)).json()
        assert stale["integration"][0]["status"] == "stale"
        assert stale["integration"][0]["expected_versions"] == {"payment": expected["payment"]}

        listed = (await api.get("/api/requirements")).json()["requirements"]
        assert (listed[0]["status"], listed[0]["current_stage"]) == ("blocked", "stage3") and listed[0]["next_action"]

        reverified = await api.post(f"{req}/repos/orders/reverify?sync=true")
        assert reverified.status_code == 200 and reverified.json()["status"] == "retest"
        new_expected = reverified.json()["integration"][0]["expected_versions"]
        assert new_expected["payment"] == expected["payment"] and new_expected["orders"] != expected["orders"]
        assert (await api.post(f"{req}/checks/AC-FLOW")).json()["status"] == "accepted"

        revision = (await api.post(f"{req}/revise")).json()
        assert (revision["status"], revision["requirement"]["version"], revision["requirement"]["run_ids"]) == ("draft", 2, {})


async def test_requirement_unified_entry_modes_lite_and_verify(tmp_path: Path) -> None:
    orders = init_sample_git_repo(tmp_path / "orders")
    ref_repo = init_sample_git_repo(tmp_path / "shared_types")
    git = GitManager(orders)
    base_sha = git.get_head_sha(orders)
    (orders / "src" / "orders.py").write_text(
        (orders / "src" / "orders.py").read_text(encoding="utf-8")
        + "\ndef can_refund(o):\n    return o.get('amount', 0) > 0\n",
        encoding="utf-8",
    )
    target_sha = git.commit_all(orders, "Add can_refund helper", paths=["src/orders.py"])
    seen_steps: list[str] = []

    def reply(d):
        seen_steps.append(d.step_key)
        if d.step_key == "S2-LiteClarify":
            return MockResponse(text_output="```markdown\n# Context\nSimple repo\n```\n```yaml\nquestions: []\n```")
        if d.step_key == "S2-Plan":
            assert d.read_only_dirs, "Reference repo should be passed in lite mode"
            return plan_response(planned_task("TASK-001", "src/orders.py", ac_refs=("AC-1",)), ac_ids=("AC-1",))
        if d.step_key == "S2-Task:TASK-001":
            original = (d.workspace_path / "src/orders.py").read_text(encoding="utf-8")
            return MockResponse(files_to_write={"src/orders.py": original + "\ndef ping():\n    return 'pong'\n"})
        if d.step_key == "S3-CR":
            return clean_review()
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse(files_to_write={"tests/test_helper.py": "def test_smoke():\n    assert True\n"})
        if d.step_key == "S3-Audit":
            return passing_audit("test_smoke", ac_id="AC-1")
        raise AssertionError(f"Unexpected step {d.step_key}")

    app = create_app(mock_workflow(orders, reply), session_token="modes-tok", requirement_store=RequirementStore(tmp_path / "hub"))
    async with api_client(app, "modes-tok") as api:
        await _register_project(api, "core", {"orders": orders, "shared_types": ref_repo})
        orders_cand = {"repo_id": "orders", "role": "write"}
        ref_cand = {"repo_id": "shared_types", "role": "reference"}

        async def run_mode(entry_mode: str, title: str, **overrides: object) -> dict:
            spec = {
                "project_id": "core",
                "title": title,
                "entry_mode": entry_mode,
                "hitl_mode": "auto",
                "candidates": [orders_cand, ref_cand],
                **overrides,
            }
            created = await api.post("/api/requirements?auto_start=false", data={"spec": json.dumps(spec)})
            assert created.status_code == 200, created.text
            req = created.json()["requirement"]
            assert req["approved_at"] is not None
            delivery = (await api.post(f"/api/requirements/{req['requirement_id']}/run?sync=true")).json()
            assert delivery["status"] == "integration", delivery
            approved = (await api.post(f"/api/requirements/{req['requirement_id']}/integration/approve")).json()
            assert approved["status"] == "accepted", approved
            return approved["requirement"]

        verified = await run_mode(
            "verify",
            "Verify can_refund",
            candidates=[{**orders_cand, "base_ref": base_sha, "target_ref": target_sha}, ref_cand],
        )
        assert "S2-Plan" not in seen_steps
        report = await api.get(f"/api/runs/{verified['run_ids']['orders']}/artifacts/verify/acceptance-report.yaml")
        acceptance = AcceptanceReportArtifact.model_validate(yaml.safe_load(report.json()["content"]))
        assert "未检查需求覆盖" in acceptance.check_scope_line and "是否满足需求，本次未检查" in acceptance.result_line

        lite = await run_mode("lite", "Lite ping", description="Add ping helper.")
        assert "S2-LiteClarify" in seen_steps

        # Screenshot-only requirement creation works without requiring text description
        img_only = await api.post(
            "/api/requirements?auto_start=false",
            data={
                "spec": json.dumps(
                    {
                        "project_id": "core",
                        "title": "Adjust button color",
                        "entry_mode": "standard",
                        "candidates": [orders_cand],
                    }
                )
            },
            files=[("files", ("shot.png", _PNG_1X1, "image/png"))],
        )
        assert img_only.status_code == 200, img_only.text
        assert img_only.json()["requirement"]["sources"][0]["kind"] == "image"

        by_id = {row["requirement_id"]: row for row in (await api.get("/api/requirements")).json()["requirements"]}
        assert (
            by_id[verified["requirement_id"]]["entry_mode"],
            by_id[verified["requirement_id"]]["stage_states"]["stage1"],
            by_id[verified["requirement_id"]]["stage_states"]["stage2"],
        ) == ("verify", "SKIPPED", "SKIPPED")
        assert (
            by_id[lite["requirement_id"]]["entry_mode"],
            by_id[lite["requirement_id"]]["stage_states"]["stage1"],
        ) == ("lite", "SKIPPED")


async def test_approval_feedback_supports_screenshots_across_all_stages(tmp_path: Path) -> None:
    orders = init_sample_git_repo(tmp_path / "orders")
    td_image_counts: list[int] = []
    plan_image_counts: list[int] = []
    task_image_counts: list[int] = []
    r_plan_calls = 0

    base_plan = {
        "goal": "调整按钮样式与提示文案",
        "non_goals": [],
        "repositories": [{"repo_id": "orders", "role": "write", "scope": "更新按钮逻辑"}],
        "requirements": [
            {
                "id": "REQ-BTN",
                "title": "按钮文案调整",
                "description": "按截图更新按钮文案",
                "repo_ids": ["orders"],
            }
        ],
        "acceptance": [
            {
                "id": "AC-BTN",
                "description": "按钮文案符合截图要求",
                "req_ids": ["REQ-BTN"],
                "repo_ids": ["orders"],
                "scope": "repository",
            }
        ],
        "dependencies": [],
    }

    def reply(d):
        nonlocal r_plan_calls
        if d.step_key == "R-Plan":
            r_plan_calls += 1
            if r_plan_calls == 2:
                assert len(d.image_paths) == 1 and "按新图改文案" in d.prompt
            return MockResponse(structured_output=base_plan)
        if d.step_key == "R-TD":
            td_image_counts.append(len(d.image_paths))
            assert (d.workspace_path / "prd.md").is_file()
            assert (d.workspace_path / "repos/orders/src/orders.py").is_file()
            if len(td_image_counts) == 2:
                assert "按一阶段TD截图调整方案" in d.prompt
            return MockResponse(text_output="# 技术设计\n\n更新 `src/orders.py` 按钮逻辑，覆盖 `AC-BTN`。\n")
        if d.step_key == "S2-Plan":
            plan_image_counts.append(len(d.image_paths))
            assert "人工微调TD备注" in d.prompt
            if d.cycle == 2:
                assert "按终审截图微调" in d.prompt
                return plan_response(planned_task("TASK-002", "src/orders.py", ac_refs=("AC-BTN",)), ac_ids=())
            return plan_response(planned_task("TASK-001", "src/orders.py", ac_refs=("AC-BTN",)), ac_ids=())
        if d.step_key.startswith("S2-Task:"):
            task_image_counts.append(len(d.image_paths))
            original = (d.workspace_path / "src/orders.py").read_text(encoding="utf-8")
            fn_name = "btn_v2" if d.step_key.endswith("TASK-002") else "btn_v1"
            return MockResponse(files_to_write={"src/orders.py": original + f"\ndef {fn_name}():\n    return True\n"})
        if d.step_key == "S3-CR":
            assert len(d.image_paths) >= 2
            return clean_review()
        if d.step_key.startswith("S3-TestGen"):
            assert len(d.image_paths) >= 2
            return MockResponse(files_to_write={"tests/test_btn.py": "def test_btn_ok():\n    assert True\n"})
        if d.step_key == "S3-Audit":
            assert len(d.image_paths) >= 2
            return passing_audit("test_btn_ok", ac_id="AC-BTN")
        raise AssertionError(f"Unexpected step {d.step_key}")

    app = create_app(
        mock_workflow(orders, reply),
        session_token="fb-tok",
        requirement_store=RequirementStore(tmp_path / "hub"),
    )
    async with api_client(app, "fb-tok") as api:
        await _register_project(api, "ui", {"orders": orders})
        created = await api.post(
            "/api/requirements",
            data={
                "spec": json.dumps(
                    {
                        "project_id": "ui",
                        "title": "Button polish",
                        "description": "Initial button update",
                        "hitl_mode": "standard",
                        "candidates": [{"repo_id": "orders", "role": "write"}],
                    }
                )
            },
        )
        assert created.status_code == 200, created.text
        req_id = created.json()["requirement"]["requirement_id"]

        # 1. Stage 1: Initial PRD generation + revision with a new screenshot
        assert (await api.post(f"/api/requirements/{req_id}/analyze")).status_code == 200
        revised = await api.post(
            f"/api/requirements/{req_id}/analyze",
            data={"feedback": "按新图改文案"},
            files=[("images", ("s1-review.png", _PNG_1X1, "image/png"))],
        )
        assert revised.status_code == 200, revised.text
        assert any(s["kind"] == "image" and s["name"] == "s1-review.png" for s in revised.json()["requirement"]["sources"])

        # 1B. Stage 1: Generate TD after PRD, revise TD with a screenshot, edit TD manually, then approve & freeze
        td_gen = await api.post(f"/api/requirements/{req_id}/td")
        assert td_gen.status_code == 200, td_gen.text
        assert td_image_counts == [1]
        assert "技术设计" in td_gen.json()["requirement"]["td_markdown"]

        td_rev = await api.post(
            f"/api/requirements/{req_id}/td",
            data={"feedback": "按一阶段TD截图调整方案"},
            files=[("images", ("s1-td-feedback.png", _PNG_1X1 + b"2", "image/png"))],
        )
        assert td_rev.status_code == 200, td_rev.text
        assert td_image_counts == [1, 2]

        td_edit = await api.put(
            f"/api/requirements/{req_id}/td",
            json={"td_markdown": td_rev.json()["requirement"]["td_markdown"] + "\n人工微调TD备注\n"},
        )
        assert td_edit.status_code == 200, td_edit.text

        assert (await api.post(f"/api/requirements/{req_id}/approve", json=base_plan)).status_code == 200
        dispatched = await api.post(f"/api/requirements/{req_id}/run?sync=true")
        assert dispatched.status_code == 200, dispatched.text
        run_id = dispatched.json()["requirement"]["run_ids"]["orders"]

        # 2. Stage 2 runs fully automatically (no TD or Plan HITL pause) -> pauses directly at Stage 3 approve_final
        snap = (await api.get(f"/api/runs/{run_id}")).json()
        assert snap["status"] == "PAUSED_HITL" and snap["pause_context"]["kind"] == "approve_final"
        assert "spec/td.md" in snap["artifacts_list"]
        assert plan_image_counts == [2]
        assert task_image_counts == [2]

        # 3. Stage 3: Reject final approval with a screenshot -> rolls back to Stage 2 cycle 2 (zero Stage 2 pause) -> pauses at approve_final
        s3_reject = await api.post(
            f"/api/runs/{run_id}/reject?sync=true",
            data={"feedback": "按终审截图微调"},
            files=[("images", ("s3-final-feedback.png", _PNG_1X1 + b"3", "image/png"))],
        )
        assert s3_reject.status_code == 200, s3_reject.text
        snap = (await api.get(f"/api/runs/{run_id}")).json()
        assert snap["status"] == "PAUSED_HITL" and snap["pause_context"]["kind"] == "approve_final"
        assert snap["current_cycle"] == 2
        assert td_image_counts == [1, 2]
        assert plan_image_counts == [2, 3]
        assert task_image_counts == [2, 3]

        # Approve cycle 2 final -> COMPLETED
        final_ok = await api.post(f"/api/runs/{run_id}/approve?sync=true")
        assert final_ok.status_code == 200 and final_ok.json()["status"] == "COMPLETED"


async def test_single_repo_requirement_skips_impact_normalizes_integration_and_uses_single_repo_prd(
    tmp_path: Path,
) -> None:
    orders = init_sample_git_repo(tmp_path / "orders")
    seen_steps: list[str] = []

    def reply(d):
        seen_steps.append(d.step_key)
        if d.step_key == "R-Impact":
            raise AssertionError("Single-repo requirement must skip R-Impact")
        if d.step_key == "R-Plan":
            assert "禁止生成 scope=integration" in d.prompt
            return MockResponse(
                structured_output={
                    "goal": "为订单增加取消接口",
                    "non_goals": [],
                    "repositories": [{"repo_id": "orders", "role": "write", "scope": "实现取消订单接口"}],
                    "requirements": [
                        {
                            "id": "REQ-CANCEL",
                            "title": "支持取消订单",
                            "description": "待支付订单可取消并将状态置为 canceled",
                            "repo_ids": ["orders"],
                        }
                    ],
                    "acceptance": [
                        {
                            "id": "AC-CANCEL-1",
                            "description": "取消订单后状态为 canceled",
                            "req_ids": ["REQ-CANCEL"],
                            "repo_ids": ["orders"],
                            "scope": "repository",
                            "required": True,
                        },
                        {
                            "id": "AC-CANCEL-INT",
                            "description": "模型误标的联调验收项应自动归并为仓内验收",
                            "req_ids": ["REQ-CANCEL"],
                            "repo_ids": ["orders"],
                            "scope": "integration",
                            "required": True,
                        },
                    ],
                    "contracts": [],
                    "dependencies": [{"producer": "orders", "consumer": "orders"}],
                    "clarifications": [],
                }
            )
        if d.step_key == "S2-Plan":
            return plan_response(
                planned_task("TASK-001", "src/orders.py", ac_refs=("AC-CANCEL-1", "AC-CANCEL-INT")),
                ac_ids=("AC-CANCEL-1", "AC-CANCEL-INT"),
            )
        if d.step_key == "S2-Task:TASK-001":
            original = (d.workspace_path / "src/orders.py").read_text(encoding="utf-8")
            return MockResponse(
                files_to_write={
                    "src/orders.py": original + "\ndef cancel_order(o):\n    return {**o, 'status': 'canceled'}\n"
                }
            )
        if d.step_key == "S3-CR":
            return clean_review()
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse(
                files_to_write={
                    "tests/test_cancel.py": (
                        "from src.orders import create_order, cancel_order\n\n"
                        "def test_cancel_order():\n    assert cancel_order(create_order(10))['status'] == 'canceled'\n"
                    )
                }
            )
        if d.step_key == "S3-Audit":
            return MockResponse(
                structured_output={
                    "summary": "Verified",
                    "verdicts": [
                        {"ac_id": "AC-CANCEL-1", "status": "Verified", "evidence_case_ids": ["test_cancel_order"]},
                        {"ac_id": "AC-CANCEL-INT", "status": "Verified", "evidence_case_ids": ["test_cancel_order"]},
                    ],
                }
            )
        raise AssertionError(f"Unexpected step {d.step_key}")

    app = create_app(
        mock_workflow(orders, reply),
        session_token="single-tok",
        requirement_store=RequirementStore(tmp_path / "hub"),
    )
    async with api_client(app, "single-tok") as api:
        await _register_project(api, "solo", {"orders": orders})
        created = await api.post(
            "/api/requirements?auto_start=false",
            data={
                "spec": json.dumps(
                    {
                        "project_id": "solo",
                        "title": "订单取消",
                        "description": "增加取消订单功能",
                        "entry_mode": "standard",
                        "hitl_mode": "auto",
                        "candidates": [{"repo_id": "orders", "role": "suggest"}],
                    }
                )
            },
        )
        assert created.status_code == 200, created.text
        req_data = created.json()["requirement"]
        assert req_data["candidates"][0]["role"] == "write"
        req_id = req_data["requirement_id"]

        analyzed = (await api.post(f"/api/requirements/{req_id}/analyze")).json()
        assert "R-Impact" not in seen_steps
        plan = analyzed["requirement"]["plan"]
        assert plan["dependencies"] == []
        assert all(ac["scope"] == "repository" for ac in plan["acceptance"])

        prd_md = analyzed["prd_markdown"]
        assert "## 2. 仓库范围\n" in prd_md
        assert "前置依赖" not in prd_md and "无（可并行）" not in prd_md
        assert "## 4. 接口与数据契约" in prd_md and "无额外接口契约说明。" in prd_md

        approved = await api.post(f"/api/requirements/{req_id}/approve", json=plan)
        assert approved.status_code == 200, approved.text

        delivered = (await api.post(f"/api/requirements/{req_id}/run?sync=true")).json()
        assert delivered["status"] == "accepted", delivered
        assert delivered["integration"] == []

        # A detached worktree can still contain the approved archive while the branch moves.
        integration = next((orders / ".agentforge/worktrees").glob("*/integration"))
        source = git_command(integration, "branch", "--show-current").strip()
        archived = git_command(integration, "rev-parse", "HEAD").strip()
        git_command(integration, "switch", "--detach")
        other = tmp_path / "other"
        git_command(orders, "worktree", "add", str(other), source)
        (other / "unreviewed.txt").write_text("not verified")
        git_command(other, "add", "unreviewed.txt")
        git_command(other, "commit", "-m", "additional change")
        original = git_command(orders, "rev-parse", "main")
        for strategy in ("merge", "squash"):
            blocked = await api.post(
                f"/api/requirements/{req_id}/repos/orders/merge", json={"strategy": strategy}
            )
            assert blocked.status_code == 422 and "交付分支" in blocked.text
            assert git_command(orders, "rev-parse", "main") == original
            assert not (orders / "unreviewed.txt").exists()

        # Keep the extra commit on a separate branch and restore the verified source.
        git_command(other, "branch", "-m", "manual-edit")
        git_command(integration, "switch", "-c", source, archived)

        # One-click local squash merge into base branch records delivery state
        merged = await api.post(
            f"/api/requirements/{req_id}/repos/orders/merge",
            json={"strategy": "squash"},
        )
        assert merged.status_code == 200, merged.text
        delivery_rec = merged.json()["requirement"]["deliveries"]["orders"]
        assert delivery_rec["head_commit_sha"] == archived
        assert delivery_rec["mode"] == "squash" and delivery_rec["commit_sha"]
        assert "def cancel_order" in (orders / "src/orders.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("manual", [False, True])
async def test_cross_repo_integration_feedback_triage_fix_and_approve(tmp_path: Path, manual: bool) -> None:
    """Multi-repo requirements use unified cross-repo integration signoff + AI triage -> targeted fix -> approve."""
    web_repo = init_sample_git_repo(tmp_path / "web")
    api_repo = init_sample_git_repo(tmp_path / "api")

    plan_calls = 0

    def reply(d) -> MockResponse:
        nonlocal plan_calls
        if d.step_key.startswith("R-IntegrationTriage:"):
            assert not manual
            assert d.mode == "read_only"
            assert (d.workspace_path / "repos" / "web" / "src" / "orders.py").is_file()
            assert (d.workspace_path / "repos" / "api" / "src" / "orders.py").is_file()
            assert len(d.image_paths) == 1
            return MockResponse(
                structured_output={
                    "root_cause_summary": "api 返回字段名为 totalCount，但 web 仍读取 total，导致联调展示为 0。",
                    "classification": "single_repo",
                    "affected_repos": ["web", "api"],
                    "fix_plans": [
                        {
                            "repo_id": "web",
                            "action": "fix",
                            "summary": "改用 totalCount 字段并补齐单测",
                            "instructions": "修改 src/orders.py 读取 totalCount 并更新测试。",
                        },
                        {
                            "repo_id": "api",
                            "action": "fix",
                            "summary": "只读参考仓不应被自动派发",
                            "instructions": "should be sanitized to no_change",
                        },
                    ],
                    "recommended_next_step": "仅修复 web 仓库的字段映射并重测。",
                }
            )
        if d.step_key == "S2-LiteClarify":
            return MockResponse(text_output="```markdown\n# Context\nSimple repo\n```\n```yaml\nquestions: []\n```")
        if d.step_key == "S2-Plan":
            plan_calls += 1
            task_id = f"TASK-00{plan_calls}"
            return plan_response(
                planned_task(task_id, "src/orders.py", ac_refs=("AC-1",)),
                ac_ids=("AC-1",),
            )
        if d.step_key == "S2-Task:TASK-001":
            original = (d.workspace_path / "src/orders.py").read_text(encoding="utf-8")
            return MockResponse(
                files_to_write={
                    "src/orders.py": original + "\ndef render_count(payload):\n    return payload.get('total', 0)\n"
                }
            )
        if d.step_key == "S2-Task:TASK-002":
            original = (d.workspace_path / "src/orders.py").read_text(encoding="utf-8")
            return MockResponse(
                files_to_write={
                    "src/orders.py": original.replace(
                        "return payload.get('total', 0)",
                        "return payload.get('totalCount', payload.get('total', 0))",
                    )
                }
            )
        if d.step_key == "S3-CR":
            return clean_review()
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse(
                files_to_write={
                    "tests/test_view.py": (
                        "from src.orders import render_count\n\n"
                        "def test_total_count():\n    assert render_count({'totalCount': 2}) == 2 or render_count({'total': 2}) == 2\n"
                    )
                }
            )
        if d.step_key == "S3-Audit":
            return MockResponse(
                structured_output={
                    "summary": "Verified",
                    "verdicts": [
                        {"ac_id": "AC-1", "status": "Verified", "evidence_case_ids": ["test_total_count"]},
                    ],
                }
            )
        raise AssertionError(f"Unexpected step {d.step_key}")

    app = create_app(
        mock_workflow(web_repo, reply),
        session_token="int-tok",
        requirement_store=RequirementStore(tmp_path / "hub"),
    )
    async with api_client(app, "int-tok") as api:
        await _register_project(api, "equip", {"web": web_repo, "api": api_repo})
        created = await api.post(
            "/api/requirements?auto_start=false",
            data={
                "spec": json.dumps(
                    {
                        "project_id": "equip",
                        "title": "前端展示总数并对接只读后端",
                        "description": "读取接口总数展示",
                        "entry_mode": "lite",
                        "hitl_mode": "auto",
                        "candidates": [
                            {"repo_id": "web", "role": "write"},
                            {"repo_id": "api", "role": "reference"},
                        ],
                    }
                )
            },
        )
        assert created.status_code == 200, created.text
        req_id = created.json()["requirement"]["requirement_id"]

        # 1. Run child repos -> reaches cross-repo integration pending state (no preset/AC needed!)
        ran = (await api.post(f"/api/requirements/{req_id}/run?sync=true")).json()
        assert ran["status"] == "integration", ran
        cross = ran["cross_repo_integration"]
        assert cross["required"] is True
        assert cross["ready"] is True
        assert cross["status"] == "pending"
        first_web_sha = cross["expected_versions"]["web"]
        assert first_web_sha and cross["expected_versions"]["api"]

        # 2. User submits integration feedback with screenshot -> AI cross-repo triage runs
        fb_resp = await api.post(
            f"/api/requirements/{req_id}/integration/feedback?manual={str(manual).lower()}",
            data={
                "description": "联调页面显示共 0 台，F12 看到后端返回 totalCount=2",
                "logs": '{"totalCount": 2, "items": ["A", "B"]}',
            },
            files=[("images", ("bug.png", _PNG_1X1, "image/png"))],
        )
        assert fb_resp.status_code == 200, fb_resp.text
        triaged = fb_resp.json()
        assert triaged["status"] == "blocked", triaged
        assert triaged["cross_repo_integration"]["status"] == "issue_open"
        fb = triaged["cross_repo_integration"]["feedbacks"][0]
        if manual:
            assert fb["triage"] is None and fb["triage_error"] is None
        else:
            assert fb["triage"]["classification"] == "single_repo"
            # Reference repo `api` must be sanitized to no_change
            plan_by_repo = {fp["repo_id"]: fp for fp in fb["triage"]["fix_plans"]}
            assert plan_by_repo["web"]["action"] == "fix"
            assert plan_by_repo["api"]["action"] == "no_change"
        att_id = fb["attachments"][0]["attachment_id"]
        raw_img = await api.get(f"/api/requirements/{req_id}/evidence-attachments/{att_id}/raw")
        assert raw_img.status_code == 200 and raw_img.content == _PNG_1X1

        # 3. User confirms & dispatches fix -> web re-runs Stage 2 + Stage 3 -> status becomes retest
        fixed_resp = await api.post(
            f"/api/requirements/{req_id}/integration/feedback/{fb['feedback_id']}/fix",
            json={"sync": True, **({"repo_ids": ["web"]} if manual else {})},
        )
        assert fixed_resp.status_code == 200, fixed_resp.text
        fixed = fixed_resp.json()
        assert fixed["status"] == "retest", fixed
        assert fixed["cross_repo_integration"]["status"] == "stale"
        second_web_sha = fixed["cross_repo_integration"]["expected_versions"]["web"]
        assert second_web_sha and second_web_sha != first_web_sha

        # 4. User re-tests and clicks one-click approve -> accepted!
        approved_resp = await api.post(
            f"/api/requirements/{req_id}/integration/approve",
            json={"note": "本地实测已显示共 2 台器材"},
        )
        assert approved_resp.status_code == 200, approved_resp.text
        final = approved_resp.json()
        assert final["status"] == "accepted", final
        assert final["cross_repo_integration"]["status"] == "passed"
        assert final["cross_repo_integration"]["feedbacks"][0]["status"] == "resolved"





async def test_web_build_profile_unblocks_automatic_script_detection(tmp_path: Path) -> None:
    repo = tmp_path / "web"
    repo.mkdir()
    git_command(repo, "init", "-b", "main")
    (repo / "package.json").write_text('{"scripts":{"test":"vitest run"}}')
    git_command(repo, "add", "package.json")
    git_command(repo, "commit", "-m", "frontend")
    app = create_app(mock_workflow(repo, lambda _: MockResponse()), session_token="web-token",
                     requirement_store=RequirementStore(tmp_path / "hub"))
    async with api_client(app, "web-token") as api:
        await _register_project(api, "store", {"web": repo})
        projects = "/api/business-projects"
        endpoint = projects + "/store/repositories/web/build-profile"
        readiness = (await api.get(projects)).json()["repo_readiness"]["store:web"]
        assert not readiness["ready"] and "构建环境" in readiness["warning"]
        request = {"spec": json.dumps({"project_id": "store", "title": "cart", "description": "add cart"})}
        blocked = await api.post("/api/requirements?auto_start=false", data=request)
        assert blocked.status_code == 422 and "Vitest" in blocked.text
        current = (await api.get(endpoint)).json()
        saved = await api.put(endpoint, json={
            "previous": None, "commit": current["commit"],
            "profile": {"test": ["npx", "--no-install", "vitest", "run"]},
        })
        assert saved.status_code == 200, saved.text
        assert (await api.get(projects)).json()["repo_readiness"]["store:web"]["ready"]
        created = await api.post("/api/requirements?auto_start=false", data=request)
        assert created.status_code == 200, created.text
        assert created.json()["requirement"]["builds"]["web"]["project"]["test"][-2:] == ["vitest", "run"]
