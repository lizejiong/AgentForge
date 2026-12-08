"""A frozen requirement can drive real isolated Git Runs in more than one repository."""

import json
import shlex
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import yaml

from agentforge.contracts.spec import SpecBundleArtifact
from agentforge.control.controller import WorkflowController
from agentforge.kernel.git_manager import GitManager
from agentforge.requirements.store import RequirementStore
from agentforge.server.app import create_app
from tests.integration.helpers import init_sample_git_repo
from tests.mocks.mock_adapter import MockAgentAdapter, MockResponse


@pytest.mark.asyncio
async def test_requirement_runs_use_frozen_spec_and_check_the_observed_commit_matrix(
    tmp_path: Path,
) -> None:
    payment = init_sample_git_repo(tmp_path / "payment")
    orders = init_sample_git_repo(tmp_path / "orders")
    bases = {
        key: GitManager(path).get_head_sha(path)
        for key, path in {"payment": payment, "orders": orders}.items()
    }
    executions: list[str] = []
    fix_dependencies = False
    invalid_dependencies = [
        {"producer": "payment", "consumer": "AC-FLOW", "needs": "verified_commit"},
    ]

    def reply(delegation):
        if delegation.step_key == "R-Plan":
            assert (delegation.workspace_path / "repos/payment/src/orders.py").is_file()
            assert not (delegation.workspace_path / "repos/payment/.git").exists()
            assert "Late refund condition" in (
                delegation.workspace_path / "sources/S1.md"
            ).read_text(encoding="utf-8")
            return MockResponse(structured_output={
                **plan,
                "dependencies": invalid_dependencies,
                "clarifications": [{"question": "Confirm refund approval", "decision": ""}],
            })
        if delegation.step_key == "R-RepairDependencies":
            assert "payment → AC-FLOW" in delegation.prompt
            assert "writable repositories" in delegation.prompt
            return MockResponse(structured_output={
                "dependencies": plan["dependencies"] if fix_dependencies else invalid_dependencies,
            })
        if delegation.step_key == "S2-Plan":
            identifier = "AC-PAYMENT" if "AC-PAYMENT" in delegation.prompt else "AC-ORDERS"
            if identifier == "AC-ORDERS":
                assert delegation.read_only_dirs, "Dependent repo should receive read-only snapshot dirs"
            executions.append(identifier)
            return MockResponse(
                structured_output={
                    "summary": "Implement the approved refund validation",
                    "tasks": [
                        {
                            "id": "TASK-001",
                            "title": "Refund",
                            "objective": "Add refund helper",
                            "ac_refs": [identifier],
                            "expected_files": ["src/orders.py"],
                            "depends_on": [],
                        }
                    ],
                }
            )
        if delegation.step_key == "S2-Task:TASK-001":
            original = (delegation.workspace_path / "src/orders.py").read_text(encoding="utf-8")
            return MockResponse(
                files_to_write={
                    "src/orders.py": original
                    + "\ndef refund(order):\n    return {**order, 'status': 'refunded'}\n"
                }
            )
        if delegation.step_key == "S3-CR":
            return MockResponse(structured_output={"summary": "Reviewed", "findings": []})
        if delegation.step_key.startswith("S3-TestGen"):
            return MockResponse(
                files_to_write={
                    "tests/test_refund.py": (
                        "from src.orders import create_order, refund\n\n"
                        "def test_refund_result():\n    assert refund(create_order(5))['status'] == 'refunded'\n"
                    )
                }
            )
        if delegation.step_key == "S3-Audit":
            identifier = "AC-PAYMENT" if "AC-PAYMENT" in delegation.prompt else "AC-ORDERS"
            return MockResponse(
                structured_output={
                    "summary": "Verified",
                    "verdicts": [
                        {
                            "ac_id": identifier,
                            "status": "Verified",
                            "required": True,
                            "evidence_case_ids": ["test_refund_result"],
                            "rationale": "Refund assertion passed",
                        }
                    ],
                }
            )
        raise AssertionError(f"Unexpected step {delegation.step_key}")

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
        "requirements": [
            {"id": "REQ-REFUND", "description": "Process refund", "source_refs": [ref]}
        ],
        "acceptance": [
            {
                "id": "AC-PAYMENT",
                "description": "Payment supports refund",
                "req_ids": ["REQ-REFUND"],
                "source_refs": [ref],
                "repo_ids": ["payment"],
                "scope": "repository",
            },
            {
                "id": "AC-ORDERS",
                "description": "Order reflects refund",
                "req_ids": ["REQ-REFUND"],
                "source_refs": [ref],
                "repo_ids": ["orders"],
                "scope": "repository",
            },
            {
                "id": "AC-FLOW",
                "description": "Both refund implementations are present at the tested commits",
                "req_ids": ["REQ-REFUND"],
                "source_refs": [ref],
                "repo_ids": ["payment", "orders"],
                "scope": "integration",
                "command": f"{sys.executable} -c {shlex.quote(integration_code)}",
            },
        ],
        "dependencies": [{"producer": "payment", "consumer": "orders", "needs": "verified_commit"}],
    }
    workflow = WorkflowController(
        payment, adapter_factory=lambda name: MockAgentAdapter(name, reply)
    )
    hub = RequirementStore(tmp_path / "hub")
    app = create_app(workflow, session_token="requirement-test", requirement_store=hub)
    transport = httpx.ASGITransport(app=app)
    headers = {"X-AF-Token": "requirement-test"}
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", headers=headers
    ) as api:
        response = await api.put(
            "/api/business-projects",
            json={
                "project_id": "sales",
                "name": "Sales",
                "repositories": [
                    {"repo_id": "payment", "path": str(payment), "base_ref": "main"},
                    {"repo_id": "orders", "path": str(orders), "base_ref": "main"},
                ],
            },
        )
        assert response.status_code == 200, response.text
        request = {
            "project_id": "sales",
            "title": "Refund",
            "authority": "approved",
            "hitl_mode": "auto",
            "candidates": [
                {"repo_id": "payment", "role": "write"},
                {"repo_id": "orders", "role": "write"},
            ],
        }
        document = (
            "x" * 120 + "\n"
        ) * 80 + "Late refund condition\nPreserve the original reference.\n"
        response = await api.post(
            "/api/requirements",
            data={"spec": json.dumps(request)},
            files={"files": ("PRD.md", document)},
        )
        assert response.status_code == 200, response.text
        record = response.json()["requirement"]
        req = f"/api/requirements/{record['requirement_id']}"
        assert record["primary_source_id"] == "S1"
        assert (hub.root / "sources" / record["sources"][0]["sha256"]).read_text() == document
        assert (await api.post(f"{req}/run?sync=true")).status_code == 422
        failed_analysis = await api.post(f"{req}/analyze")
        assert failed_analysis.status_code == 422, failed_analysis.text
        assert "payment → AC-FLOW" in failed_analysis.json()["detail"]
        assert (await api.get(req)).json()["requirement"]["plan"] is None

        fix_dependencies = True
        analyzed = await api.post(f"{req}/analyze")
        assert analyzed.status_code == 200, analyzed.text
        stored_plan = analyzed.json()["requirement"]["plan"]
        assert stored_plan["acceptance"][2]["id"] == "AC-FLOW"
        assert stored_plan["acceptance"][2]["command"] == ""
        assert stored_plan["dependencies"] == [{**plan["dependencies"][0], "contract_id": None}]
        assert stored_plan["clarifications"] == [{"question": "Confirm refund approval", "decision": ""}]
        changed = subprocess.run(
            [
                "git",
                "-c",
                "user.name=Dev",
                "-c",
                "user.email=dev@example.com",
                "-C",
                str(payment),
                "commit",
                "--allow-empty",
                "-m",
                "advance main independently",
            ],
            check=True,
            capture_output=True,
        )
        assert changed.returncode == 0
        approved = await api.post(f"{req}/approve", json=plan)
        assert approved.status_code == 200, approved.text
        dispatched = await api.post(f"{req}/run?sync=true")
        assert dispatched.status_code == 200, dispatched.text
        status = dispatched.json()
        assert status["status"] == "integration", (status["requirement"]["dispatch_error"], status["repositories"])
        assert executions == ["AC-PAYMENT", "AC-ORDERS"]
        for repo in status["repositories"]:
            run = repo["run_id"]
            snap = (await api.get(f"/api/runs/{run}")).json()
            assert snap["planned_stages"] == ["stage2", "stage3"]
            assert snap["base_commit_sha"] == bases[repo["repo_id"]]
            spec = (await api.get(f"/api/runs/{run}/artifacts/spec/spec-bundle.yaml")).json()
            bundle = SpecBundleArtifact.model_validate(yaml.safe_load(spec["content"]))
            assert bundle.required_acs == [f"AC-{repo['repo_id'].upper()}"]
            context = (await api.get(f"/api/runs/{run}/artifacts/spec/context.md")).json()
            assert "Late refund condition" in context["content"]
        expected = status["integration"][0]["expected_versions"]
        wrong = await api.post(
            f"{req}/evidence",
            json={
                "ac_id": "AC-FLOW",
                "versions": bases,
                "passed": True,
                "details": "Wrong revision",
            },
        )
        assert wrong.status_code == 422
        passed = await api.post(f"{req}/checks/AC-FLOW")
        assert passed.status_code == 200, passed.text
        assert passed.json()["status"] == "accepted", passed.json()
        recorded = await api.post(
            f"{req}/evidence",
            json={
                "ac_id": "AC-FLOW",
                "versions": expected,
                "passed": True,
                "details": "Deployment used both verified commits",
            },
        )
        assert recorded.status_code == 200, recorded.text
        assert recorded.json()["integration"][0]["evidence"]["origin"] == "external"
        revisited = await api.post(f"{req}/run?sync=true")
        assert revisited.json()["requirement"]["run_ids"] == status["requirement"]["run_ids"]
        assert executions == ["AC-PAYMENT", "AC-ORDERS"]

        order_snapshot = (await api.get(f"/api/runs/{status['requirement']['run_ids']['orders']}")).json()
        order_wt = GitManager(orders).integration_dir(order_snapshot["run_slug"])
        (order_wt / "src" / "followup.py").write_text("FOLLOWUP = True\n", encoding="utf-8")
        GitManager(orders).commit_all(order_wt, "Refresh refund implementation", paths=["src/followup.py"])
        stale = (await api.get(req)).json()
        assert stale["integration"][0]["status"] == "stale"
        assert stale["integration"][0]["expected_versions"] == {"payment": expected["payment"]}

        listed = (await api.get("/api/requirements")).json()["requirements"]
        assert listed[0]["status"] == "blocked"
        assert listed[0]["current_stage"] == "stage3"
        assert listed[0]["next_action"]

        reverified = await api.post(f"{req}/repos/orders/reverify?sync=true")
        assert reverified.status_code == 200, reverified.text
        assert reverified.json()["status"] == "retest"
        new_expected = reverified.json()["integration"][0]["expected_versions"]
        assert new_expected["payment"] == expected["payment"]
        assert new_expected["orders"] != expected["orders"]

        repassed = await api.post(f"{req}/checks/AC-FLOW")
        assert repassed.status_code == 200, repassed.text
        assert repassed.json()["status"] == "accepted"

        revision = await api.post(f"{req}/revise")
        assert revision.json()["status"] == "draft"
        assert revision.json()["requirement"]["version"] == 2
        assert revision.json()["requirement"]["run_ids"] == {}


@pytest.mark.asyncio
async def test_requirement_unified_entry_modes_lite_manual_verify(tmp_path: Path) -> None:
    orders = init_sample_git_repo(tmp_path / "orders")
    ref_repo = init_sample_git_repo(tmp_path / "shared_types")
    git = GitManager(orders)
    base_sha = git.get_head_sha(orders)
    # Create a feature commit on orders so verify mode has a real diff to inspect.
    (orders / "src" / "orders.py").write_text(
        (orders / "src" / "orders.py").read_text(encoding="utf-8")
        + "\ndef can_refund(order):\n    return order.get('amount', 0) > 0\n",
        encoding="utf-8",
    )
    target_sha = git.commit_all(orders, "Add can_refund helper", paths=["src/orders.py"])

    seen_steps: list[str] = []

    def reply(delegation):
        seen_steps.append(delegation.step_key)
        if delegation.step_key == "S2-LiteClarify":
            return MockResponse(text_output="```markdown\n# Context\nSimple repo\n```\n```yaml\nquestions: []\n```")
        if delegation.step_key == "S2-Plan":
            assert delegation.read_only_dirs, "Reference repo should be passed in lite/manual modes"
            return MockResponse(
                structured_output={
                    "summary": "Implement helper",
                    "acceptance_criteria": [
                        {"id": "AC-1", "description": "Helper works", "required": True}
                    ],
                    "tasks": [
                        {
                            "id": "TASK-001",
                            "title": "Add helper",
                            "objective": "Add helper function",
                            "ac_refs": ["AC-1"],
                            "expected_files": ["src/orders.py"],
                            "depends_on": [],
                        }
                    ],
                }
            )
        if delegation.step_key == "S2-Task:TASK-001":
            original = (delegation.workspace_path / "src/orders.py").read_text(encoding="utf-8")
            return MockResponse(
                files_to_write={"src/orders.py": original + "\ndef ping():\n    return 'pong'\n"}
            )
        if delegation.step_key == "S3-CR":
            return MockResponse(structured_output={"summary": "Reviewed", "findings": []})
        if delegation.step_key.startswith("S3-TestGen"):
            return MockResponse(
                files_to_write={
                    "tests/test_helper.py": "def test_smoke():\n    assert True\n"
                }
            )
        if delegation.step_key == "S3-Audit":
            return MockResponse(
                structured_output={
                    "summary": "Verified",
                    "verdicts": [
                        {
                            "ac_id": "AC-1",
                            "status": "Verified",
                            "required": True,
                            "evidence_case_ids": ["test_smoke"],
                            "rationale": "Passed",
                        }
                    ],
                }
            )
        raise AssertionError(f"Unexpected step {delegation.step_key}")

    workflow = WorkflowController(
        orders, adapter_factory=lambda name: MockAgentAdapter(name, reply)
    )
    hub = RequirementStore(tmp_path / "hub")
    app = create_app(workflow, session_token="modes-test", requirement_store=hub)
    transport = httpx.ASGITransport(app=app)
    headers = {"X-AF-Token": "modes-test"}
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", headers=headers
    ) as api:
        proj_resp = await api.put(
            "/api/business-projects",
            json={
                "project_id": "core",
                "name": "Core",
                "repositories": [
                    {"repo_id": "orders", "path": str(orders), "base_ref": "main"},
                    {"repo_id": "shared_types", "path": str(ref_repo), "base_ref": "main"},
                ],
            },
        )
        assert proj_resp.status_code == 200, proj_resp.text

        # 1. verify mode: skips Stage 1 & Stage 2, runs Stage 3 directly against base_sha..target_sha
        verify_create = await api.post(
            "/api/requirements?auto_start=false",
            data={
                "spec": json.dumps(
                    {
                        "project_id": "core",
                        "title": "Verify can_refund",
                        "entry_mode": "verify",
                        "hitl_mode": "auto",
                        "candidates": [
                            {
                                "repo_id": "orders",
                                "role": "write",
                                "base_ref": base_sha,
                                "target_ref": target_sha,
                            },
                            {"repo_id": "shared_types", "role": "reference"},
                        ],
                    }
                )
            },
        )
        assert verify_create.status_code == 200, verify_create.text
        verify_id = verify_create.json()["requirement"]["requirement_id"]
        assert verify_create.json()["requirement"]["approved_at"] is not None
        verify_run = await api.post(f"/api/requirements/{verify_id}/run?sync=true")
        assert verify_run.status_code == 200, verify_run.text
        assert verify_run.json()["status"] == "accepted", verify_run.json()
        assert "S2-Plan" not in seen_steps

        # 2. manual mode: skips Stage 1, freezes manual spec in Stage 2, finishes Stage 3
        manual_create = await api.post(
            "/api/requirements?auto_start=false",
            data={
                "spec": json.dumps(
                    {
                        "project_id": "core",
                        "title": "Manual ping helper",
                        "entry_mode": "manual",
                        "manual_spec_text": "# Spec\nAdd ping() returning 'pong'.",
                        "hitl_mode": "auto",
                        "candidates": [
                            {"repo_id": "orders", "role": "write"},
                            {"repo_id": "shared_types", "role": "reference"},
                        ],
                    }
                )
            },
        )
        assert manual_create.status_code == 200, manual_create.text
        manual_id = manual_create.json()["requirement"]["requirement_id"]
        manual_run = await api.post(f"/api/requirements/{manual_id}/run?sync=true")
        assert manual_run.status_code == 200, manual_run.text
        assert manual_run.json()["status"] == "accepted", manual_run.json()

        # 3. lite mode: skips Stage 1, runs quick clarify + Stage 2 + Stage 3
        lite_create = await api.post(
            "/api/requirements?auto_start=false",
            data={
                "spec": json.dumps(
                    {
                        "project_id": "core",
                        "title": "Lite ping helper",
                        "description": "Add a ping helper returning pong.",
                        "entry_mode": "lite",
                        "hitl_mode": "auto",
                        "candidates": [
                            {"repo_id": "orders", "role": "write"},
                            {"repo_id": "shared_types", "role": "reference"},
                        ],
                    }
                )
            },
        )
        assert lite_create.status_code == 200, lite_create.text
        lite_id = lite_create.json()["requirement"]["requirement_id"]
        lite_run = await api.post(f"/api/requirements/{lite_id}/run?sync=true")
        assert lite_run.status_code == 200, lite_run.text
        assert lite_run.json()["status"] == "accepted", lite_run.json()
        assert "S2-LiteClarify" in seen_steps

        summaries = (await api.get("/api/requirements")).json()["requirements"]
        by_id = {row["requirement_id"]: row for row in summaries}
        assert by_id[verify_id]["entry_mode"] == "verify"
        assert by_id[verify_id]["stage_states"]["stage1"] == "SKIPPED"
        assert by_id[verify_id]["stage_states"]["stage2"] == "SKIPPED"
        assert by_id[manual_id]["entry_mode"] == "manual"
        assert by_id[manual_id]["stage_states"]["stage1"] == "SKIPPED"
        assert by_id[lite_id]["entry_mode"] == "lite"
        assert by_id[lite_id]["stage_states"]["stage1"] == "SKIPPED"
