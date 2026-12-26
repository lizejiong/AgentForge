"""Unit tests for source truth, Wave declarations, gate policies, Stage 3 re-entry, reconcile/rollback, drift, and reviews."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agentforge.config.external import McpProviderConfig, ProjectExternalGovernanceConfig
from agentforge.config.loader import build_role_resolver, load_config, save_config
from agentforge.contracts.external import (
    ExternalChange,
    ExternalDocRefInput,
    ExternalDriftEvidence,
    ExternalReference,
    ExternalStateObservation,
)
from agentforge.contracts.impl import TaskDAGArtifact, TaskItem
from agentforge.control.controller import WorkflowController
from agentforge.e2e.acceptance import evaluate_e2e_acceptance
from agentforge.e2e.models import E2ePlannedCase, E2eRunSummary, E2eTestPlan
from agentforge.e2e.snapshot import build_acceptance_snapshot
from agentforge.external_gate.gate import ExternalChangeGate
from agentforge.external_gate.lease import ExternalTestLeases
from agentforge.external_gate.manifest import (
    ManifestEntry,
    MergedManifest,
    touched_task_declarations,
)
from agentforge.external_gate.static_checks import static_checks
from agentforge.kernel.external_store import ExternalStore
from agentforge.kernel.store import EventLog, RunRecord, SqliteStateStore, utc_now_iso
from agentforge.mcp_runtime.client import McpClient
from agentforge.requirements._external_sources import fetch_references, trusted_plan
from agentforge.requirements._publisher import enqueue_publications
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.models import (
    BusinessProject,
    DeliveryPlan,
    Repository,
    RepositoryProgress,
    RequirementRecord,
)
from agentforge.requirements.plan import verify_plan
from agentforge.requirements.store import RequirementStore
from agentforge.reviews.requirement import collect_requirement_evidence
from agentforge.stages._external import plan_target_errors, verify_external_contract
from agentforge.stages.context import StagePauseSignal
from tests.integration.helpers import create_run, git_command, init_sample_git_repo
from tests.mocks.mock_adapter import (
    MockAgentAdapter,
    MockResponse,
    clean_review,
    plan_response,
    planned_task,
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(cwd), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
        text=True, stderr=subprocess.DEVNULL,
    ).strip()


def _provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> McpProviderConfig:
    kinds = {
        "af_kb_fetch": "read", "af_kb_search": "read", "af_inspect": "read", "af_translate": "stateless",
        "af_plan": "mutation", "af_apply": "mutation", "af_rollback": "mutation",
        "af_get_apply_status": "read", "af_acquire_lease": "mutation", "af_release_lease": "mutation",
        "af_publish": "mutation",
    }
    provider = McpProviderConfig(
        command=sys.executable,
        args=["-I", "-m", "agentforge.mcp_runtime.mock_server", "--state", str(tmp_path / "mock.db")],
        categories=["wiki", "config_center", "database"], supports_lease=True,
        operations={tool: {"kind": kind} for tool, kind in kinds.items()},
    )
    path = tmp_path / "org.yaml"
    path.write_text(yaml.safe_dump({"agent": {"mcps": {"mock": provider.model_dump(mode="json")}}}), encoding="utf-8")
    monkeypatch.setenv("AGENTFORGE_ORG_CONFIG", str(path))
    return provider


def _change(value=15, *, change_id="CH-1", operation="update", env="test", resource_id="settings"):
    return {
        "change_id": change_id, "resource_id": resource_id, "target_object": "refund.limit",
        "operation": operation, "change_type": "configuration", "environment": env,
        "summary": "Update refund limit", "req_ids": ["REQ-X"], "ac_refs": ["AC-X"],
        "payload_or_path": {"value": value},
    }


def _make_record(repo: Path, base_sha: str, *, refs=None) -> RequirementRecord:
    return RequirementRecord(
        requirement_id="req_1", lineage_id="req_1", title="Refund limit", project_id="demo",
        created_at=utc_now_iso(), external_doc_refs=refs or [],
        candidates=[{
            "repo_id": "orders", "path": repo, "base_ref": "main", "base_commit_sha": base_sha, "role": "write",
        }],
        sources=[],
        plan=DeliveryPlan.model_validate({
            "goal": "Support refund limit",
            "repositories": [{"repo_id": "orders", "role": "write", "scope": "Orders"}],
            "requirements": [{"id": "REQ-X", "title": "Refund limit", "description": "Add limit", "repo_ids": ["orders"]}],
            "acceptance": [{"id": "AC-X", "description": "Authorized refund succeeds", "scope": "repository",
                            "req_ids": ["REQ-X"], "repo_ids": ["orders"]}],
            "clarifications": [{
                "id": "Q-1", "category": "source_conflict",
                "conflict_sources": ["wiki:orders-policy@v1", "repo:orders@base"],
                "question": "Which timeout applies?", "recommended": "15d", "decision": "",
            }],
        }),
    )


async def test_stage1_fetch_references_and_source_conflict_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _provider(tmp_path, monkeypatch)
    gov = ProjectExternalGovernanceConfig.model_validate({"resources": {
        "wiki": {"resource_id": "wiki", "provider_id": "mock", "category": "wiki"},
    }})
    resolver = build_role_resolver(tmp_path, external_resources=gov)
    role = resolver.resolve_for_step("analyst", entry_mode="standard", step_key="R-Analyze", mode="read_only")
    record = _make_record(tmp_path, "a" * 40, refs=[
        ExternalDocRefInput(doc_id="orders-policy"),
        ExternalDocRefInput(resource_id="wiki", doc_url="https://mock.invalid/docs/orders-policy"),
    ])
    context, refs = await fetch_references(record, role)
    assert "reference_only" in context
    assert len(refs) == 1 and refs[0].doc_id == "orders-policy" and refs[0].stale is True

    store = RequirementStore(tmp_path / "hub")
    store.save_project(BusinessProject(project_id="demo", name="Demo", external_resources=gov))
    store.create(record)
    ctrl = RequirementController(WorkflowController(tmp_path), store)

    # Confirm source_conflict via human API -> passes verify_plan
    confirmed = ctrl.confirm_clarification("req_1", "Q-1", "Follow repo 15d", "pm-alice", ["orders@base"])
    assert confirmed.plan is not None
    assert confirmed.plan.clarifications[0].decision_audit is not None
    assert confirmed.plan.clarifications[0].decision_audit.actor == "pm-alice"
    verify_plan(confirmed, confirmed.plan)

    # Subsequent AI proposal attempting to alter or erase confirmed source_conflict preserves protected item
    tampered = confirmed.plan.model_copy(deep=True)
    tampered.clarifications = []
    sanitized = trusted_plan(confirmed, tampered)
    assert len(sanitized.clarifications) == 1
    assert sanitized.clarifications[0].decision == "Follow repo 15d"


def test_wave_ownership_isolation_plan_targets_and_static_checks(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "--allow-empty", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    decl_dir = tmp_path / ".agentforge" / "external-changes"
    decl_dir.mkdir(parents=True)
    (decl_dir / "TASK-1.yaml").write_text("external_changes: []\n", encoding="utf-8")
    (decl_dir / "TASK-2.yaml").write_text("external_changes: []\n", encoding="utf-8")
    _git(tmp_path, "add", ".agentforge")
    _git(tmp_path, "commit", "-qm", "task edits two declarations")
    head = _git(tmp_path, "rev-parse", "HEAD")
    assert touched_task_declarations(tmp_path, base, head) == {
        ".agentforge/external-changes/TASK-1.yaml",
        ".agentforge/external-changes/TASK-2.yaml",
    }

    # plan_target_errors flags duplicate target in same wave and unbound resource
    gov = ProjectExternalGovernanceConfig.model_validate({"resources": {
        "settings": {
            "resource_id": "settings", "provider_id": "mock", "category": "config_center",
            "test": {"physical_target_key": "cfg://test/orders"},
        },
    }})
    ctx = SimpleNamespace(config=SimpleNamespace(
        external_resources=gov,
        project=SimpleNamespace(external_resource_ids=None),
    ))
    dag = TaskDAGArtifact(
        header={
            "artifact_id": "art_dag", "artifact_type": "task_dag", "run_id": "r1",
            "cycle": 1, "stage": "stage2", "version": 1, "status": "draft", "producer": "test",
        },
        summary="s",
        tasks=[
            TaskItem(id="TASK-1", title="a", objective="a", wave=1, external_change_targets=["settings:refund.limit"]),
            TaskItem(id="TASK-2", title="b", objective="b", wave=1, external_change_targets=["settings:refund.limit"]),
            TaskItem(id="TASK-3", title="c", objective="c", wave=2, external_change_targets=["missing:k"]),
        ],
    )
    errs = plan_target_errors(ctx, dag)
    assert any("both own" in err for err in errs)
    assert any("unbound external resource" in err for err in errs)

    # static_checks blocks destructive SQL and secret literals
    sql_change = ExternalChange.model_validate({
        "change_id": "SQL-1", "resource_id": "db", "target_object": "orders",
        "operation": "migrate", "change_type": "sql_migration", "environment": "test",
        "summary": "Drop old table", "req_ids": ["REQ-1"], "ac_refs": ["AC-1"],
        "payload_or_path": {"path": "migrations/001.sql"},
    })
    assert any(c.rule_id == "NON_DESTRUCTIVE_SQL" for c in static_checks(sql_change, "DROP TABLE orders;"))
    assert any(c.rule_id == "NON_DESTRUCTIVE_SQL" for c in static_checks(sql_change, "TRUNCATE orders;"))
    assert static_checks(sql_change, "ALTER TABLE orders ADD COLUMN limit_days INT DEFAULT 15;") == []

    secret_change = ExternalChange.model_validate(_change({"api_token": "plain"}))
    assert any(c.rule_id == "NO_CREDENTIALS" for c in static_checks(secret_change, {"api_token": "plain"}))


async def test_gate_auto_low_risk_reject_drift_and_reconcile_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _provider(tmp_path, monkeypatch)
    gov = ProjectExternalGovernanceConfig.model_validate({"resources": {
        "auto_cfg": {
            "resource_id": "auto_cfg", "provider_id": "mock", "category": "config_center",
            "test": {"physical_target_key": "mock://test/auto", "approval_policy": "auto_low_risk"},
        },
        "blocked_cfg": {
            "resource_id": "blocked_cfg", "provider_id": "mock", "category": "config_center",
            "test": {"physical_target_key": "mock://test/blocked", "params": {"static_blocker": "true"}},
        },
        "partial_cfg": {
            "resource_id": "partial_cfg", "provider_id": "mock", "category": "config_center",
            "test": {"physical_target_key": "mock://test/partial", "params": {"apply_mode": "partial_apply"}},
        },
        "unknown_cfg": {
            "resource_id": "unknown_cfg", "provider_id": "mock", "category": "config_center",
            "test": {"physical_target_key": "mock://test/unknown", "params": {"apply_mode": "unknown_apply"}},
        },
        "irrev_cfg": {
            "resource_id": "irrev_cfg", "provider_id": "mock", "category": "config_center",
            "test": {"physical_target_key": "mock://test/irrev", "params": {"reversible": "false"}},
        },
    }})
    client = McpClient({"mock": provider}, cwd=tmp_path)
    db = SqliteStateStore(tmp_path / "run.db")
    journal = ExternalStore(db.db_path)
    leases = ExternalTestLeases(tmp_path / "hub")

    def _run(run_id: str) -> RunRecord:
        return RunRecord(
            run_id=run_id, project_id="p", run_slug=run_id, entry_mode="standard", hitl_mode="standard",
            status="RUNNING", orig_branch="main", base_commit_sha="a" * 40, integration_branch=f"af/{run_id}",
            created_at=utc_now_iso(), updated_at=utc_now_iso(),
        )

    def _manifest(res_id: str, op="update", val=15) -> MergedManifest:
        res = gov.resources[res_id]
        return MergedManifest(entries=[ManifestEntry(
            ExternalChange.model_validate(_change(val, resource_id=res_id, operation=op)),
            "TASK-1.yaml", val, f"d-{val}", {"test": res.test.physical_target_key},
        )])

    gate = ExternalChangeGate(journal, client, gov.resources, EventLog(tmp_path / "e.jsonl", run_id="r"), leases=leases)

    # 1. auto_low_risk approves update automatically; delete still requires HITL
    r_auto = _run("run_auto")
    auto_res = await gate.evaluate_test(r_auto, 1, "req_auto", "b" * 40, _manifest("auto_cfg"), apply=True)
    assert auto_res.state == "ready"
    assert journal.plans("run_auto")[0]["approval_status"] == "AUTO_APPROVED"

    r_del = _run("run_del")
    del_res = await gate.evaluate_test(r_del, 1, "req_del", "b" * 40, _manifest("auto_cfg", op="delete"), apply=True)
    assert del_res.state == "external_change_approval"
    # Rejection routes to rework
    rej_res = await gate.evaluate_test(
        r_del, 1, "req_del", "b" * 40, _manifest("auto_cfg", op="delete"),
        apply=True, approved_digest=del_res.digest, actor="dev", rejected_reason="Too risky",
    )
    assert rej_res.state == "rework"

    # 2. Provider static blocker blocks approval
    r_blk = _run("run_blk")
    blk_res = await gate.evaluate_test(r_blk, 1, "req_blk", "b" * 40, _manifest("blocked_cfg"), apply=True)
    assert blk_res.state == "external_policy_blocked"

    # 3. partial_apply -> UNKNOWN_PENDING_RECONCILE -> reconcile_pending auto-rolls back to ROLLBACK_DONE
    r_part = _run("run_part")
    p1 = await gate.evaluate_test(r_part, 1, "req_part", "b" * 40, _manifest("partial_cfg"), apply=True)
    p2 = await gate.evaluate_test(
        r_part, 1, "req_part", "b" * 40, _manifest("partial_cfg"),
        apply=True, approved_digest=p1.digest, actor="dev",
    )
    assert p2.state == "external_reconcile_auth"
    assert await gate.reconciler.reconcile_pending("run_part", {}) == []
    assert journal.executions("run_part")[0]["status"] == "ROLLBACK_DONE"

    # 4. unknown_apply -> reconcile_pending remains blocked and preserves original idempotency_key
    r_unk = _run("run_unk")
    u1 = await gate.evaluate_test(r_unk, 1, "req_unk", "b" * 40, _manifest("unknown_cfg"), apply=True)
    u2 = await gate.evaluate_test(
        r_unk, 1, "req_unk", "b" * 40, _manifest("unknown_cfg"),
        apply=True, approved_digest=u1.digest, actor="dev",
    )
    assert u2.state == "external_reconcile_auth"
    orig_key = journal.executions("run_unk")[0]["idempotency_key"]
    assert await gate.reconciler.reconcile_pending("run_unk", {}) == ["unknown_cfg"]
    row_unk = journal.executions("run_unk")[0]
    assert row_unk["status"] == "UNKNOWN_PENDING_RECONCILE"
    assert row_unk["idempotency_key"] == orig_key and row_unk["pending_apply_id"] == orig_key

    # 5. Irreversible change blocks rollback cleanly (ROLLBACK_BLOCKED)
    r_irrev = _run("run_irrev")
    i1 = await gate.evaluate_test(r_irrev, 1, "req_irrev", "b" * 40, _manifest("irrev_cfg"), apply=True)
    i2 = await gate.evaluate_test(
        r_irrev, 1, "req_irrev", "b" * 40, _manifest("irrev_cfg"),
        apply=True, approved_digest=i1.digest, actor="dev",
    )
    assert i2.state == "ready"
    assert await gate.reconciler.compensate("run_irrev", {}) == ["irrev_cfg"]
    assert journal.executions("run_irrev")[0]["status"] == "ROLLBACK_BLOCKED"

    # 6. Drifted remote version blocks rollback via ERR_VERSION_CONFLICT (ROLLBACK_BLOCKED)
    # Mutate auto_cfg remotely so version advances past run_auto's after_version
    auto_res_obj = gov.resources["auto_cfg"]
    plan_remote = await client.call(
        auto_res_obj, "af_plan", {"change_spec": {"changes": [_manifest("auto_cfg", val=99).entries[0].provider_payload()]}},
        scope="test_apply",
    )
    await client.call(
        auto_res_obj, "af_apply", {
            "plan_id": plan_remote["plan_id"], "mode": "direct_apply",
            "idempotency_key": "external-out-of-band-drift", "expected_version": plan_remote["expected_version"],
        }, scope="test_apply",
    )
    assert await gate.reconciler.compensate("run_auto", {}) == ["auto_cfg"]
    assert journal.executions("run_auto")[0]["status"] == "ROLLBACK_BLOCKED"


async def test_stage3_contract_guard_reenters_gate_only_when_external_changes_modify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _provider(tmp_path, monkeypatch)
    gov = ProjectExternalGovernanceConfig.model_validate({"resources": {
        "settings": {
            "resource_id": "settings", "provider_id": "mock", "category": "config_center",
            "test": {"physical_target_key": "mock://test/stage3", "approval_policy": "hitl"},
        },
    }})
    async def no_cli_registry(*_args):
        return None
    monkeypatch.setattr("agentforge.adapters.runner.verify_cli_registry", no_cli_registry)
    monkeypatch.setenv("AGENTFORGE_HUB", str(tmp_path / "hub"))

    repo = init_sample_git_repo(tmp_path, [sys.executable, "-c", "print('test ok')"])
    org = tmp_path / "org.yaml"
    raw = yaml.safe_load(org.read_text(encoding="utf-8"))
    raw["external_resources"] = gov.model_dump(mode="json")
    org.write_text(yaml.safe_dump(raw), encoding="utf-8")
    cfg = load_config(repo)
    cfg.project.offline_test = [sys.executable, "-c", "print('offline ok')"]
    save_config(repo, cfg)
    git_command(repo, "add", "-A")
    git_command(repo, "commit", "-m", "offline test")

    def respond(delegation):
        if delegation.step_key == "S2-Plan":
            task = planned_task("TASK-001", ".agentforge/external-changes/TASK-001.yaml")
            task.external_change_targets = ["settings:refund.limit"]
            return plan_response(task)
        if delegation.step_key == "S2-Task:TASK-001":
            return MockResponse(files_to_write={
                ".agentforge/external-changes/TASK-001.yaml": yaml.safe_dump({"external_changes": [
                    {**_change(15), "ac_refs": ["AC-001"]}
                ]}),
            })
        if delegation.step_key == "S3-CR":
            return clean_review()
        return MockResponse()

    ctrl = WorkflowController(repo, adapter_factory=lambda name: MockAgentAdapter(name, respond))
    run = create_run(ctrl, "manual", "s3-guard")
    paused = await ctrl.execute_run(run.run_id)
    assert paused.pause_context["kind"] == "external_change_approval"
    await ctrl.decide_external(
        run.run_id, action="approve", actor="dev", digest=paused.pause_context["approval_digest"], background=False,
    )

    # Build StageContext on the integration worktree
    engine = ctrl._engine_for_run(ctrl.store.get_run(run.run_id))
    integ = engine.git.integration_dir(run.run_slug)
    ctx = SimpleNamespace(
        run=ctrl.store.get_run(run.run_id),
        config=engine._role_resolver(engine.load_run_meta(run.run_slug)).config,
        store=ctrl.store,
        git=engine.git,
        integration_dir=integ,
        cmd_runner=SimpleNamespace(run_check=lambda *_a, **_kw: _passed_check()),
        event_log=EventLog(engine.event_log_path(run.run_slug), run_id=run.run_id),
        extra_state={"final_approved": True, "external_hub_root": str(tmp_path / "hub")},
        pause_hitl=lambda step, _q, msg, extra=None: (_ for _ in ()).throw(
            StagePauseSignal("PAUSED_HITL", "HITL_APPROVAL", msg)
        ),
        upsert_step=lambda *_a, **_kw: None,
        escalate=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("unexpected escalate")),
    )

    # Code-only commit keeps external contract valid and preserves final_approved
    (integ / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(integ, "add", "app.py")
    _git(integ, "commit", "-qm", "code only fix")
    await verify_external_contract(ctx)
    assert ctx.extra_state.get("final_approved") is True

    # Editing external declaration invalidates old approval & pauses at S3-ExternalChangeGate
    (integ / ".agentforge" / "external-changes" / "TASK-001.yaml").write_text(
        yaml.safe_dump({"external_changes": [{**_change(30), "ac_refs": ["AC-001"]}]}), encoding="utf-8",
    )
    _git(integ, "add", ".agentforge")
    _git(integ, "commit", "-qm", "modify external change in S3-Fix")
    with pytest.raises(StagePauseSignal, match="Approve the version-bound test changes"):
        await verify_external_contract(ctx)


async def _passed_check():
    return SimpleNamespace(passed=True)


async def test_e2e_drift_triage_block_and_requirement_review_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _provider(tmp_path, monkeypatch)
    gov = ProjectExternalGovernanceConfig.model_validate({"resources": {
        "settings": {
            "resource_id": "settings", "provider_id": "mock", "category": "config_center",
            "test": {"physical_target_key": "mock://test/drift"},
        },
        "wiki": {
            "resource_id": "wiki", "provider_id": "mock", "category": "wiki",
            "publication": {"enabled": True, "destination_acl": "team:demo"},
        },
    }})
    # 1. E2E acceptance evaluates drifted run as stale
    plan = E2eTestPlan(
        enabled=True,
        target_repo_id="orders",
        cases=[E2ePlannedCase(
            case_id="REQ-1-UI", ac_ids=["AC-X"], required=True,
            action="create", target_path="e2e/req-1.spec.yaml", summary="Refund UI check",
        )],
    )
    snap = build_acceptance_snapshot({"orders": "a" * 40}, plan, revision=1).model_copy(update={
        "external_env_targets": {"settings": "mock://test/drift"},
        "external_env_versions": {"settings": "v2"},
    })
    drift = ExternalDriftEvidence(
        resource_id="settings", physical_target_key="mock://test/drift",
        expected_version="v2", observed_version="v3",
        observation_status="confirmed_drift", summary="Drifted during E2E",
    )
    drifted_run = E2eRunSummary(
        e2e_run_id="e2e_1", requirement_id="req_1", repo_id="orders", purpose="acceptance",
        sequence=1, status="error", snapshot=snap, external_drift=[drift],
        started_at=utc_now_iso(), finished_at=utc_now_iso(),
    )
    summary = evaluate_e2e_acceptance(
        plan, snap, [drifted_run], [], repos_ready=True, requirement_id="req_1",
    )
    assert summary.status == "stale" and "external_environment_drift" in summary.reasons

    # 2. Cross-repo integration triage observes external drift without calling AI and blocks code fix dispatch
    repo = tmp_path / "orders"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "commit", "--allow-empty", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")

    def forbidden_adapter(_name):
        raise AssertionError("AI triage must not run when deterministic drift is confirmed")

    workflow = WorkflowController(repo, adapter_factory=forbidden_adapter)
    store = RequirementStore(tmp_path / "hub")
    project = store.save_project(BusinessProject(
        project_id="demo", name="Demo", external_resources=gov,
        repositories=[Repository(repo_id="orders", path=repo)],
    ))
    req_ctrl = RequirementController(workflow, store)
    rec = _make_record(repo, base).model_copy(update={
        "approved_at": utc_now_iso(),
        "run_ids": {"orders": "run_orders"},
        "external_test_baseline": {
            "settings": ExternalStateObservation(physical_target_key="mock://test/drift", current_version="v99"),
        },
        "plan": _make_record(repo, base).plan.model_copy(update={
            "external_references": [
                ExternalReference(
                    provider_id="mock", resource_id="wiki", doc_id="orders-policy",
                    doc_version="v1", title="Order policy", stale=True,
                ),
            ],
        }),
    })
    store.create(rec)
    workflow.store.create_run(RunRecord(
        run_id="run_orders", project_id=workflow.default_project.project_id, run_slug="orders",
        entry_mode="standard", hitl_mode="standard", status="COMPLETED", orig_branch="main",
        base_commit_sha=base, integration_branch="af/orders", verified_commit_sha=base,
        created_at=utc_now_iso(), updated_at=utc_now_iso(),
    ))
    monkeypatch.setattr(
        req_ctrl, "_repository_progress",
        lambda _r, _p: [RepositoryProgress(
            repo_id="orders", run_id="run_orders", status="COMPLETED", verified_commit_sha=base,
        )],
    )
    # Persist an applied execution and a publication row so requirement review collects all 4 external categories
    ext_store = ExternalStore(workflow.store.db_path)
    ext_store.save_plans("run_orders", [{
        "plan_record_id": "pl_1", "run_id": "run_orders", "cycle": 1, "requirement_revision": 1,
        "candidate_head_sha": base, "manifest_digest": "m", "payload_digests_json": "{}",
        "binding_digest": "b", "resource_id": "settings", "physical_target_key": "mock://test/drift",
        "provider_id": "mock", "provider_plan_id": "p", "plan_hash": "h", "expected_version": "v1",
        "risk_level": "low", "reversible": 1, "snapshot_ref": "s", "static_checks_json": "[]",
        "diff_json": "[]", "approval_status": "APPROVED", "approval_digest": "d",
        "created_at": utc_now_iso(), "updated_at": utc_now_iso(),
    }])
    ext_store.reserve(ext_store.plans("run_orders")[0], "idem_1")
    ext_store.applied("idem_1", {"ok": True, "apply_status": "applied", "after_version": "v2"})
    with store.connect(write=True) as conn:
        enqueue_publications(conn, rec, project, "on_spec_frozen")

    with pytest.raises(ValueError, match="外部环境"):
        await req_ctrl.submit_integration_feedback("req_1", "Refund failed", manual=True, allow_single_repo=True)
    triaged = await req_ctrl.submit_integration_feedback(
        "req_1", "Refund timeout mismatch in test env", allow_single_repo=True,
    )
    fb = triaged.requirement.integration_review.feedbacks[0]
    assert fb.triage is not None
    assert fb.triage.classification == "environment"
    assert fb.triage.external_drift and fb.triage.external_drift[0].observation_status == "confirmed_drift"

    with pytest.raises(ValueError, match="漂移证据"):
        await req_ctrl.dispatch_integration_fix("req_1", fb.feedback_id, repo_ids=["orders"])

    # 3. Requirement review collects references (stale), drift, applied changes, and publications
    evidence = collect_requirement_evidence(req_ctrl, "req_1").evidence
    ids = {item.id for item in evidence}
    assert "external:references" in ids
    assert "external:drift:settings" in ids
    assert "external:applied:settings" in ids
    assert any(eid.startswith("external:publication:") for eid in ids)
    ref_ev = next(item for item in evidence if item.id == "external:references")
    assert "1 stale" in ref_ev.detail
    assert json.loads(next(item for item in evidence if item.id == "external:drift:settings").detail)["observation_status"] == "confirmed_drift"
    _ = provider
