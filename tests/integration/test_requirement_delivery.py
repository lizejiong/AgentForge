"""Integration tests for single-repo and multi-repo requirement delivery."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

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


async def _register_project(api, project_id: str, repos: dict[str, Path]) -> None:
    resp = await api.put(
        "/api/business-projects",
        json={
            "project_id": project_id,
            "name": project_id.title(),
            "repositories": [{"repo_id": rid, "path": str(path), "base_ref": "main"} for rid, path in repos.items()],
        },
    )
    assert resp.status_code == 200, resp.text


async def test_requirement_runs_use_frozen_spec_and_check_the_observed_commit_matrix(tmp_path: Path) -> None:
    payment = init_sample_git_repo(tmp_path / "payment")
    orders = init_sample_git_repo(tmp_path / "orders")
    bases = {k: GitManager(p).get_head_sha(p) for k, p in {"payment": payment, "orders": orders}.items()}
    executions: list[str] = []
    fix_dependencies = False
    invalid_deps = [{"producer": "payment", "consumer": "AC-FLOW", "needs": "verified_commit"}]

    ref = "S1#L81-L82"
    integration_code = (
        "import json\nfrom pathlib import Path\n"
        "assert set(json.loads(Path('commit-matrix.json').read_text())) == {'payment', 'orders'}\n"
        "for repo in ('payment', 'orders'):\n"
        "    assert 'def refund' in Path(f'repos/{repo}/src/orders.py').read_text()\n"
    )
    plan = {
        "repositories": [
            {"repo_id": "payment", "role": "write", "scope": "Refund payment"},
            {"repo_id": "orders", "role": "write", "scope": "Update order status"},
        ],
        "requirements": [{"id": "REQ-REFUND", "description": "Process refund", "source_refs": [ref]}],
        "acceptance": [
            {"id": "AC-PAYMENT", "description": "Payment supports refund", "req_ids": ["REQ-REFUND"], "source_refs": [ref], "repo_ids": ["payment"], "scope": "repository"},
            {"id": "AC-ORDERS", "description": "Order reflects refund", "req_ids": ["REQ-REFUND"], "source_refs": [ref], "repo_ids": ["orders"], "scope": "repository"},
            {
                "id": "AC-FLOW",
                "description": "Both refund implementations exist at tested commits",
                "req_ids": ["REQ-REFUND"],
                "source_refs": [ref],
                "repo_ids": ["payment", "orders"],
                "scope": "integration",
                "command": f"{sys.executable} -c {shlex.quote(integration_code)}",
            },
        ],
        "dependencies": [{"producer": "payment", "consumer": "orders", "needs": "verified_commit"}],
    }

    def reply(d):
        if d.step_key == "R-Plan":
            assert (d.workspace_path / "repos/payment/src/orders.py").is_file()
            assert not (d.workspace_path / "repos/payment/.git").exists()
            assert "Late refund condition" in (d.workspace_path / "sources/S1.md").read_text(encoding="utf-8")
            return MockResponse(structured_output={
                **plan,
                "dependencies": invalid_deps,
                "clarifications": [{"question": "Confirm refund approval", "decision": ""}],
            })
        if d.step_key == "R-RepairDependencies":
            assert "payment → AC-FLOW" in d.prompt and "writable repositories" in d.prompt
            return MockResponse(structured_output={"dependencies": plan["dependencies"] if fix_dependencies else invalid_deps})
        if d.step_key == "S2-Plan":
            ac_id = "AC-PAYMENT" if "AC-PAYMENT" in d.prompt else "AC-ORDERS"
            if ac_id == "AC-ORDERS":
                assert d.read_only_dirs, "Dependent repo should receive read-only snapshot dirs"
            executions.append(ac_id)
            return plan_response(planned_task("TASK-001", "src/orders.py", ac_refs=(ac_id,)), ac_ids=())
        if d.step_key == "S2-Task:TASK-001":
            original = (d.workspace_path / "src/orders.py").read_text(encoding="utf-8")
            return MockResponse(files_to_write={"src/orders.py": original + "\ndef refund(order):\n    return {**order, 'status': 'refunded'}\n"})
        if d.step_key == "S3-CR":
            return clean_review()
        if d.step_key.startswith("S3-TestGen"):
            return MockResponse(
                files_to_write={"tests/test_refund.py": "from src.orders import create_order, refund\n\ndef test_refund_result():\n    assert refund(create_order(5))['status'] == 'refunded'\n"}
            )
        if d.step_key == "S3-Audit":
            return passing_audit("test_refund_result", ac_id="AC-PAYMENT" if "AC-PAYMENT" in d.prompt else "AC-ORDERS")
        raise AssertionError(f"Unexpected step {d.step_key}")

    hub = RequirementStore(tmp_path / "hub")
    app = create_app(mock_workflow(payment, reply), session_token="req-tok", requirement_store=hub)
    async with api_client(app, "req-tok") as api:
        await _register_project(api, "sales", {"payment": payment, "orders": orders})
        document = ("x" * 120 + "\n") * 80 + "Late refund condition\nPreserve the original reference.\n"
        spec = {
            "project_id": "sales",
            "title": "Refund",
            "authority": "approved",
            "hitl_mode": "auto",
            "candidates": [{"repo_id": "payment", "role": "write"}, {"repo_id": "orders", "role": "write"}],
        }
        created = await api.post("/api/requirements", data={"spec": json.dumps(spec)}, files={"files": ("PRD.md", document)})
        assert created.status_code == 200, created.text
        record = created.json()["requirement"]
        req = f"/api/requirements/{record['requirement_id']}"
        assert record["primary_source_id"] == "S1"
        assert (hub.root / "sources" / record["sources"][0]["sha256"]).read_text() == document
        assert (await api.post(f"{req}/run?sync=true")).status_code == 422

        # Unrepaired invalid dependency fails analysis; repaired dependency succeeds and strips agent command
        failed = await api.post(f"{req}/analyze")
        assert failed.status_code == 422 and "payment → AC-FLOW" in failed.json()["detail"]
        assert (await api.get(req)).json()["requirement"]["plan"] is None

        fix_dependencies = True
        analyzed = await api.post(f"{req}/analyze")
        assert analyzed.status_code == 200, analyzed.text
        stored_plan = analyzed.json()["requirement"]["plan"]
        assert stored_plan["acceptance"][2]["command"] == ""
        assert stored_plan["dependencies"] == [{**plan["dependencies"][0], "contract_id": None}]
        assert stored_plan["clarifications"] == [{"question": "Confirm refund approval", "decision": ""}]

        git_command(payment, "commit", "--allow-empty", "-m", "advance main independently")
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
            assert "Late refund condition" in (await api.get(f"/api/runs/{run_id}/artifacts/spec/context.md")).json()["content"]

        # Integration check + external evidence + idempotent re-run
        expected = status["integration"][0]["expected_versions"]
        assert (await api.post(f"{req}/evidence", json={"ac_id": "AC-FLOW", "versions": bases, "passed": True, "details": "Wrong"})).status_code == 422
        assert (await api.post(f"{req}/checks/AC-FLOW")).json()["status"] == "accepted"
        recorded = await api.post(f"{req}/evidence", json={"ac_id": "AC-FLOW", "versions": expected, "passed": True, "details": "OK"})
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


async def test_requirement_unified_entry_modes_lite_manual_verify(tmp_path: Path) -> None:
    orders = init_sample_git_repo(tmp_path / "orders")
    ref_repo = init_sample_git_repo(tmp_path / "shared_types")
    git = GitManager(orders)
    base_sha = git.get_head_sha(orders)
    (orders / "src" / "orders.py").write_text(
        (orders / "src" / "orders.py").read_text(encoding="utf-8") + "\ndef can_refund(o):\n    return o.get('amount', 0) > 0\n",
        encoding="utf-8",
    )
    target_sha = git.commit_all(orders, "Add can_refund helper", paths=["src/orders.py"])
    seen_steps: list[str] = []

    def reply(d):
        seen_steps.append(d.step_key)
        if d.step_key == "S2-LiteClarify":
            return MockResponse(text_output="```markdown\n# Context\nSimple repo\n```\n```yaml\nquestions: []\n```")
        if d.step_key == "S2-Plan":
            assert d.read_only_dirs, "Reference repo should be passed in lite/manual modes"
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
            spec = {"project_id": "core", "title": title, "entry_mode": entry_mode, "hitl_mode": "auto", "candidates": [orders_cand, ref_cand], **overrides}
            created = await api.post("/api/requirements?auto_start=false", data={"spec": json.dumps(spec)})
            assert created.status_code == 200, created.text
            req = created.json()["requirement"]
            assert req["approved_at"] is not None
            delivery = (await api.post(f"/api/requirements/{req['requirement_id']}/run?sync=true")).json()
            assert delivery["status"] == "accepted", delivery
            return delivery["requirement"]

        verified = await run_mode("verify", "Verify can_refund", candidates=[{**orders_cand, "base_ref": base_sha, "target_ref": target_sha}, ref_cand])
        assert "S2-Plan" not in seen_steps
        report = await api.get(f"/api/runs/{verified['run_ids']['orders']}/artifacts/verify/acceptance-report.yaml")
        acceptance = AcceptanceReportArtifact.model_validate(yaml.safe_load(report.json()["content"]))
        assert "未检查需求覆盖" in acceptance.check_scope_line and "是否满足需求，本次未检查" in acceptance.result_line

        manual = await run_mode("manual", "Manual ping", manual_spec_text="# Spec\nAdd ping().")
        lite = await run_mode("lite", "Lite ping", description="Add ping helper.")
        assert "S2-LiteClarify" in seen_steps

        by_id = {row["requirement_id"]: row for row in (await api.get("/api/requirements")).json()["requirements"]}
        assert (by_id[verified["requirement_id"]]["entry_mode"], by_id[verified["requirement_id"]]["stage_states"]["stage1"], by_id[verified["requirement_id"]]["stage_states"]["stage2"]) == ("verify", "SKIPPED", "SKIPPED")
        assert (by_id[manual["requirement_id"]]["entry_mode"], by_id[manual["requirement_id"]]["stage_states"]["stage1"]) == ("manual", "SKIPPED")
        assert (by_id[lite["requirement_id"]]["entry_mode"], by_id[lite["requirement_id"]]["stage_states"]["stage1"]) == ("lite", "SKIPPED")
