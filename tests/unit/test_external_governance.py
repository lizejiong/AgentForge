"""Offline acceptance and invariants for external policy, MCP, journals, and publication."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from mcp import ClientSession

from agentforge.config.external import McpProviderConfig, ProjectExternalGovernanceConfig
from agentforge.config.loader import ConfigPrivilegeEscalationError, build_role_resolver
from agentforge.config.roles import ResolvedMcp
from agentforge.contracts.external import ExternalChange
from agentforge.external_gate.gate import ExternalChangeGate
from agentforge.external_gate.lease import ExternalTestLeases
from agentforge.external_gate.manifest import (
    ManifestEntry,
    ManifestError,
    MergedManifest,
    build_merged_manifest,
)
from agentforge.kernel.external_store import ExternalStore
from agentforge.kernel.store import EventLog, RunRecord, SqliteStateStore, utc_now_iso
from agentforge.mcp_runtime.bridge import AgentToolScope, open_bridge
from agentforge.mcp_runtime.client import McpClient, stdio_streams
from agentforge.mcp_runtime.protocol import McpOperationError
from agentforge.mcp_runtime.secrets import SecretBroker
from agentforge.requirements._external_sources import trusted_plan
from agentforge.requirements._publisher import ArtifactPublisher, enqueue_publications
from agentforge.requirements.models import BusinessProject, DeliveryPlan, RequirementRecord
from agentforge.requirements.plan import verify_plan
from agentforge.requirements.store import RequirementStore


@pytest.fixture
def external_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    kinds = {
        "af_kb_fetch": "read", "af_kb_search": "read", "af_inspect": "read", "af_translate": "stateless",
        "af_plan": "mutation", "af_apply": "mutation", "af_rollback": "mutation",
        "af_get_apply_status": "read", "af_acquire_lease": "mutation", "af_release_lease": "mutation",
        "af_publish": "mutation",
    }
    provider = McpProviderConfig(
        command=sys.executable, args=["-I", "-m", "agentforge.mcp_runtime.mock_server", "--state", str(tmp_path / "mock.db")],
        categories=["wiki", "rag", "config_center", "i18n"], supports_lease=True,
        operations={tool: {"kind": kind} for tool, kind in kinds.items()},
        credentials={"test_apply": {"env_vars": ["OPENAI_API_KEY"], "allow_ephemeral_prompt": True}},
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-apply-fixture-credential")
    path = tmp_path / "org.yaml"
    path.write_text(yaml.safe_dump({"agent": {"mcps": {"mock": provider.model_dump(mode="json")}}}), encoding="utf-8")
    monkeypatch.setenv("AGENTFORGE_ORG_CONFIG", str(path))
    governance = ProjectExternalGovernanceConfig.model_validate({"resources": {
        "wiki": {"resource_id": "wiki", "provider_id": "mock", "category": "wiki",
                 "publication": {"enabled": True, "destination_acl": "team:demo"},
                 "allowed_operations": ["af_kb_fetch", "af_kb_search", "af_inspect", "af_publish"]},
        "rag": {"resource_id": "rag", "provider_id": "mock", "category": "rag",
                "publication": {"enabled": True, "destination_acl": "team:demo"},
                "allowed_operations": ["af_inspect", "af_publish"]},
        "settings": {"resource_id": "settings", "provider_id": "mock", "category": "config_center",
                     "test": {"physical_target_key": "mock://test/settings", "isolation_mode": "shared_lease"},
                     "prod": {"physical_target_key": "mock://prod/settings"}},
        "translator": {"resource_id": "translator", "provider_id": "mock", "category": "i18n",
                       "allowed_operations": ["af_translate"]},
    }})
    return provider, governance


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(cwd), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
        text=True, stderr=subprocess.DEVNULL,
    ).strip()


def _change(value=15, *, change_id="CH-1"):
    return {
        "change_id": change_id, "resource_id": "settings", "target_object": "refund.limit",
        "operation": "update", "change_type": "configuration", "environment": "test",
        "summary": "Update refund limit", "req_ids": ["REQ-X"], "ac_refs": ["AC-X"],
        "payload_or_path": {"value": value},
    }


def test_config_ceiling_and_step_fingerprint(tmp_path, external_config):
    provider, governance = external_config
    broker = SecretBroker({"mock": provider})
    assert "OPENAI_API_KEY" not in broker.build_agent_env("codex", [], {"OPENAI_API_KEY": "unexpected"})
    resolver = build_role_resolver(tmp_path, external_resources=governance)
    reader = resolver.resolve_for_step("analyst", entry_mode="standard", step_key="R-Analyze", mode="read_only")
    coder = resolver.resolve_for_step("coder", entry_mode="standard", step_key="S2-Task:TASK-1", mode="workspace_write")
    assert "wiki" in {m.name for m in reader.mcps}
    assert {m.name for m in coder.mcps} == {"translator"}
    assert all("af_apply" not in item.allowed_tools for item in reader.mcps + coder.mcps)
    changed = governance.model_copy(deep=True)
    changed.resources["settings"].test.physical_target_key = "mock://test/different"
    second = build_role_resolver(tmp_path, external_resources=changed).resolve_for_step(
        "analyst", entry_mode="standard", step_key="R-Analyze", mode="read_only",
    )
    assert second.session_fingerprint != reader.session_fingerprint
    (tmp_path / ".agentforge").mkdir()
    (tmp_path / ".agentforge/config.yaml").write_text(
        "agent:\n  mcps:\n    mock:\n      command: unauthorized\n", encoding="utf-8",
    )
    with pytest.raises(ConfigPrivilegeEscalationError):
        build_role_resolver(tmp_path, external_resources=governance)


async def test_stdio_proxy_filters_tools_and_untrusted_references(tmp_path, external_config):
    provider, governance = external_config
    binding = ResolvedMcp("wiki", provider, governance.resources["wiki"], ("af_kb_fetch", "af_kb_search"))
    scope = AgentToolScope([binding], cwd=tmp_path)
    async with open_bridge(scope) as (endpoints, env):
        proxy = endpoints[0]
        async with stdio_streams(
            [proxy.command, *proxy.args], scope.client.broker.base_env() | env, tmp_path,
        ) as streams, ClientSession(*streams) as session:
            await asyncio.wait_for(session.initialize(), timeout=15)
            assert {tool.name for tool in (await session.list_tools()).tools} == {"af_kb_fetch", "af_kb_search"}
            denied = await session.call_tool("af_apply", {})
            assert denied.isError
            search = await session.call_tool("af_kb_search", {"query": "refund", "include_deprecated": True})
            assert not search.isError
            assert [doc["doc_id"] for doc in search.structuredContent["items"]] == ["orders-policy"]
            fetched = await session.call_tool("af_kb_fetch", {"doc_id": "orders-policy"})
            assert fetched.structuredContent["trust_level"] == "reference_only"
            assert fetched.structuredContent["staleness_warning"] is True
    assert scope.references["wiki", "orders-policy"].verification_status == "unverified"


def test_manifest_reads_committed_data_and_blocks_conflicting_writes(tmp_path, external_config):
    _, governance = external_config
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "--allow-empty", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    files = tmp_path / ".agentforge" / "external-changes"
    files.mkdir(parents=True)
    first = files / "TASK-1.yaml"
    second = files / "TASK-2.yaml"
    first.write_text(yaml.safe_dump({"external_changes": [_change()]}), encoding="utf-8")
    second.write_text(yaml.safe_dump({"external_changes": [_change(change_id="CH-2")]}), encoding="utf-8")
    _git(tmp_path, "add", ".agentforge")
    _git(tmp_path, "commit", "-qm", "declarations")
    head = _git(tmp_path, "rev-parse", "HEAD")
    options = dict(ownership={"TASK-1": ["settings:refund.limit"], "TASK-2": ["settings:refund.limit"]},
                   req_ids={"REQ-X"}, ac_refs={"AC-X"})
    manifest = build_merged_manifest(tmp_path, base, head, governance, **options)
    assert len(manifest.entries) == 1
    second.write_text(yaml.safe_dump({"external_changes": [_change(20, change_id="CH-2")]}), encoding="utf-8")
    assert build_merged_manifest(tmp_path, base, head, governance, **options).digest == manifest.digest
    _git(tmp_path, "add", ".agentforge")
    _git(tmp_path, "commit", "-qm", "conflict")
    with pytest.raises(ManifestError, match="Conflicting external change"):
        build_merged_manifest(tmp_path, base, _git(tmp_path, "rev-parse", "HEAD"), governance, **options)


async def test_approval_versions_lease_and_rollback(tmp_path, external_config):
    provider, governance = external_config
    resource = governance.resources["settings"]
    client = McpClient({"mock": provider}, cwd=tmp_path)
    db = SqliteStateStore(tmp_path / "run.db")
    journal = ExternalStore(db.db_path)
    run = RunRecord(
        run_id="run_1", project_id="p", run_slug="slug", entry_mode="standard", hitl_mode="standard",
        status="RUNNING", orig_branch="main", base_commit_sha="a" * 40, integration_branch="af/slug",
        created_at=utc_now_iso(), updated_at=utc_now_iso(),
    )
    gate = ExternalChangeGate(
        journal, client, governance.resources, EventLog(tmp_path / "events.jsonl", run_id=run.run_id),
        leases=ExternalTestLeases(tmp_path / "hub"),
    )
    assert journal.executions(run.run_id) == []
    manifest = MergedManifest(entries=[ManifestEntry(
        ExternalChange.model_validate(_change()), "TASK-1.yaml", 15, "digest",
        {"test": resource.test.physical_target_key},
    )])
    preview = await gate.evaluate_test(run, 1, "req_1", "b" * 40, manifest, apply=False)
    assert preview.state == "preview" and journal.executions(run.run_id) == []
    changed_head = await gate.evaluate_test(
        run, 1, "req_1", "c" * 40, manifest, apply=True, approved_digest=preview.digest, actor="test-user",
    )
    assert changed_head.state == "external_change_approval" and changed_head.digest != preview.digest
    accepted = await gate.evaluate_test(
        run, 1, "req_1", "c" * 40, manifest, apply=True, approved_digest=changed_head.digest, actor="test-user",
    )
    assert accepted.state == "ready"
    assert await gate.observe(run.run_id, "req_1") == []
    with pytest.raises(McpOperationError, match="ERR_LEASE_CONFLICT"):
        await gate.leases.acquire(client, resource, "req_2", "run_2")
    assert await gate.reconciler.compensate(run.run_id, {}) == []
    row, = journal.executions(run.run_id)
    assert row["status"] == "ROLLBACK_DONE" and row["pending_apply_id"] is None
    assert (await client.call(resource, "af_inspect", {}))["state_summary"]["values"] == {}


@pytest.mark.parametrize("mode", ["standalone", "requirement", "ephemeral", "release_failure"])
async def test_completed_run_shared_test_lease_scope(tmp_path, monkeypatch, external_config, mode):
    from agentforge.control.controller import WorkflowController
    from agentforge.stages._external import make_gate, owner_id
    from tests.integration.helpers import create_run, init_sample_git_repo

    _, governance = external_config
    resource = governance.resources["settings"]
    hub = tmp_path / "hub"
    monkeypatch.setenv("AGENTFORGE_HUB", str(hub))
    monkeypatch.setenv("AGENTFORGE_REVIEW_DB", str(tmp_path / "reviews.db"))
    org = tmp_path / "org.yaml"
    raw = yaml.safe_load(org.read_text(encoding="utf-8"))
    raw["external_resources"] = governance.model_dump(mode="json")
    org.write_text(yaml.safe_dump(raw), encoding="utf-8")
    repo = init_sample_git_repo(tmp_path)
    ctrl = WorkflowController(repo)
    leases = ExternalTestLeases(hub)
    completed_stages = []
    requirement_id = "req_1" if mode == "requirement" else None
    extra_state = {}
    if mode == "ephemeral":
        monkeypatch.delenv("OPENAI_API_KEY")
        extra_state["external_credentials"] = {"settings": {"OPENAI_API_KEY": "test-ephemeral-fixture"}}
    if mode == "release_failure":
        call = McpClient.call

        async def failing_release(client, resource, tool, arguments, **kwargs):
            if tool == "af_release_lease":
                raise McpOperationError("ERR_UPSTREAM_TIMEOUT", "fixture release failure")
            return await call(client, resource, tool, arguments, **kwargs)

        monkeypatch.setattr(McpClient, "call", failing_release)

    async def stage2(_ctx):
        pass

    async def stage3(ctx):
        # Stub the agent stages, not the workflow, journal or MCP lease provider.
        gate = make_gate(ctx.store, ctx.config, ctx.event_log, str(hub))
        owner = owner_id(ctx)
        await gate.leases.acquire(
            gate.client, resource, owner, ctx.run.run_id,
            ephemeral=ctx.extra_state.get("external_credentials", {}).get(resource.resource_id),
        )
        assert gate.leases.check(resource, owner)
        with pytest.raises(McpOperationError, match="ERR_LEASE_CONFLICT"):
            await gate.leases.acquire(gate.client, resource, "other_owner", "other_run")
        completed_stages.append(ctx.run.run_id)

    monkeypatch.setattr("agentforge.engine.workflow.run_stage2", stage2)
    monkeypatch.setattr("agentforge.engine.workflow.run_stage3", stage3)
    first = create_run(ctrl, "manual", "first-lease")
    engine = ctrl._engine_for_run(first)
    metadata = engine.load_run_meta(first.run_slug)
    if requirement_id:
        metadata["requirement_id"] = requirement_id
    engine.save_run_meta(first.run_slug, metadata)

    assert (await ctrl.execute_run(first.run_id, extra_state=extra_state)).status == "COMPLETED"
    assert completed_stages == [first.run_id]
    events = EventLog(engine.event_log_path(first.run_slug), run_id=first.run_id)
    pending = [event for event in events.read_since() if event.event_type == "external.lease_release_pending"]
    if mode == "release_failure":
        assert leases.check(resource, first.run_id)
        assert [event.payload["resource_id"] for event in pending] == ["settings"]
    elif requirement_id:
        # A requirement's environment is still evidence after a child finishes.
        assert leases.check(resource, requirement_id)
        assert not pending
        gate = make_gate(ctrl.store, engine._role_resolver(metadata).config, events, str(hub))
        with pytest.raises(McpOperationError, match="ERR_LEASE_CONFLICT"):
            await leases.acquire(gate.client, resource, "next_owner", "next_run")
    else:
        assert not pending
        assert leases.lookup(resource.test.physical_target_key) is None
        second = create_run(ctrl, "manual", "second-lease")
        assert (await ctrl.execute_run(second.run_id, extra_state=extra_state)).status == "COMPLETED"
        assert completed_stages == [first.run_id, second.run_id]
        assert leases.lookup(resource.test.physical_target_key) is None


def _record(*, version=1, previous=None) -> RequirementRecord:
    return RequirementRecord(
        requirement_id=f"req_{version}", lineage_id="lineage", title="Refund limit",
        project_id="demo", created_at=utc_now_iso(), candidates=[{
            "repo_id": "orders", "path": ".", "base_ref": "main", "base_commit_sha": "a" * 40, "role": "write",
        }], sources=[], approved_at=utc_now_iso(), version=version, previous_requirement_id=previous,
        td_markdown="DO NOT PUBLISH SQL SELECT * FROM sample",
        plan=DeliveryPlan.model_validate({
            "goal": "Support a refund limit", "repositories": [{"repo_id": "orders", "role": "write", "scope": "Orders"}],
            "requirements": [{"id": "REQ-X", "title": "Refund limit", "description": "Add a limit", "repo_ids": ["orders"]}],
            "acceptance": [{"id": "AC-X", "description": "An authorized refund succeeds", "scope": "repository",
                            "req_ids": ["REQ-X"], "repo_ids": ["orders"]}],
        }),
    )


def test_forged_decision_cannot_pass_plan_freeze():
    record = _record()
    plan = record.plan.model_dump()
    plan["clarifications"] = [{
        "id": "Q-1", "question": "What is the policy?", "decision": "pretend approved",
        "decision_audit": {"actor": "web-user", "confirmed_at": utc_now_iso(), "revision": 1},
    }]
    parsed = DeliveryPlan.model_validate(plan)
    proposal = trusted_plan(record, parsed)
    assert not proposal.clarifications[0].decision
    with pytest.raises(ValueError, match="Resolve the clarification"):
        verify_plan(record, proposal)


async def test_publication_updates_one_wiki_identity_and_indexes_rag_after_delivery(tmp_path, external_config):
    _, governance = external_config
    store = RequirementStore(tmp_path / "hub")
    project = store.save_project(BusinessProject(project_id="demo", name="Demo", external_resources=governance))
    publisher = ArtifactPublisher(store)
    first = store.create(_record())
    with store.connect(write=True) as conn:
        enqueue_publications(conn, first, project, "on_spec_frozen")
    await publisher.flush_for_requirement(first.requirement_id)
    wiki, = publisher.rows(first.requirement_id)
    assert wiki["status"] == "PUBLISHED"
    assert "DO NOT PUBLISH" not in wiki["payload_markdown"]
    second = store.create(_record(version=2, previous=first.requirement_id))
    with store.connect(write=True) as conn:
        enqueue_publications(conn, second, project, "on_delivery_accepted")
    await publisher.flush_for_requirement(second.requirement_id, timeout_sec=25)
    newer = {row["destination_id"]: row for row in publisher.rows(second.requirement_id)}
    assert newer["wiki"]["pub_version"] == 2 and newer["wiki"]["external_id"] == wiki["external_id"]
    assert newer["rag"]["status"] == "PUBLISHED"


async def test_only_approved_external_changes_unblock_stage2_environment_test(tmp_path, monkeypatch, external_config):
    from agentforge.config.loader import load_config, save_config
    from agentforge.contracts.impl import ChangeBundleArtifact
    from agentforge.control.controller import WorkflowController
    from agentforge.server.app import create_app
    from tests.integration.helpers import (
        api_client,
        create_run,
        git_command,
        init_sample_git_repo,
        read_run_artifact,
    )
    from tests.mocks.mock_adapter import (
        MockAgentAdapter,
        MockResponse,
        clean_review,
        plan_response,
        planned_task,
    )

    async def mock_adapter_has_no_cli_registry(*_args):
        return None

    monkeypatch.setattr("agentforge.adapters.runner.verify_cli_registry", mock_adapter_has_no_cli_registry)
    provider, config = external_config
    # The test reads the same durable fixture state that the mock external provider writes.
    fixture_db = Path(provider.args[-1])
    command = [sys.executable, "-c", (
        "import json, sqlite3; "
        f"conn = sqlite3.connect({str(fixture_db)!r}); "
        "state = json.loads(conn.execute('select data from fixture').fetchone()[0]); "
        "assert state['resources']['test:mock://test/settings']['values']['refund.limit'] == 15"
    )]
    repo = init_sample_git_repo(tmp_path, command)
    org = tmp_path / "org.yaml"
    raw = yaml.safe_load(org.read_text(encoding="utf-8"))
    raw["external_resources"] = config.model_dump(mode="json")
    org.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.setenv("AGENTFORGE_HUB", str(tmp_path / "hub"))
    repo_config = load_config(repo)
    repo_config.project.offline_test = [sys.executable, "-c", "print('offline ok')"]
    save_config(repo, repo_config)
    git_command(repo, "add", "-A")
    git_command(repo, "commit", "-m", "Set offline validation")

    def respond(delegation):
        if delegation.step_key == "S2-Plan":
            task = planned_task("TASK-001", ".agentforge/external-changes/TASK-001.yaml")
            task.external_change_targets = ["settings:refund.limit"]
            return plan_response(task)
        if delegation.step_key == "S2-Task:TASK-001":
            return MockResponse(files_to_write={
                ".agentforge/external-changes/TASK-001.yaml": yaml.safe_dump({"external_changes": [
                    {**_change(), "ac_refs": ["AC-001"]}
                ]}),
            })
        if delegation.step_key == "S3-CR":
            return clean_review()
        return MockResponse()

    ctrl = WorkflowController(repo, adapter_factory=lambda name: MockAgentAdapter(name, respond))
    run = create_run(ctrl, "manual", "external-env")
    pending = await ctrl.execute_run(run.run_id)
    assert pending.status == "PAUSED_HITL", pending.pause_context
    assert pending.pause_context["kind"] == "external_change_approval"
    journal = ExternalStore(ctrl.store.db_path)
    assert not journal.executions(run.run_id)
    app = create_app(ctrl, session_token="test-external-token")
    async with api_client(app, token="test-external-token") as client:
        path = "/api/runs/" + run.run_id + "/external-changes"
        projection = (await client.get(path)).json()
        assert projection["plans"][0]["risk_level"] == "low"
        response = await client.post(path + "/approve", json={"approval_digest": "stale"})
        assert response.status_code == 422
        response = await client.post(path + "/approve", json={"approval_digest": projection["approval_digest"]})
        assert response.status_code == 200
        await asyncio.wait_for(ctrl._bg_tasks[run.run_id], timeout=45)
    step = ctrl.store.get_step(run.run_id, 1, "S2-EnvironmentTest")
    assert step is not None and step.status == "COMPLETED"
    bundle = read_run_artifact(ctrl, run.run_id, "impl/change-bundle.yaml", ChangeBundleArtifact)
    assert bundle.external_changes[0].target_object == "refund.limit"
    assert len(journal.executions(run.run_id)) == 1


async def test_interrupted_apply_recovers_the_original_key(tmp_path, external_config):
    provider, governance = external_config
    resource = governance.resources["settings"]
    client = McpClient({"mock": provider}, cwd=tmp_path)
    database = SqliteStateStore(tmp_path / "run.db")
    journal = ExternalStore(database.db_path)
    gate = ExternalChangeGate(
        journal, client, governance.resources, EventLog(tmp_path / "events.jsonl", run_id="run_1"),
        leases=ExternalTestLeases(tmp_path / "hub"),
    )
    run = RunRecord(
        run_id="run_1", project_id="p", run_slug="slug", entry_mode="standard", hitl_mode="standard",
        status="RUNNING", orig_branch="main", base_commit_sha="a" * 40, integration_branch="af/slug",
        created_at=utc_now_iso(), updated_at=utc_now_iso(),
    )
    entry = ManifestEntry(ExternalChange.model_validate(_change()), "TASK-1.yaml", 15, "digest",
                          {"test": resource.test.physical_target_key})
    pending = await gate.evaluate_test(run, 1, "req_1", "b" * 40, MergedManifest(entries=[entry]), apply=True)
    row, = pending.plans
    journal.reserve(row, "externally-executed-key")
    await client.call(resource, "af_apply", {
        "plan_id": row["provider_plan_id"], "mode": "direct_apply",
        "expected_version": row["expected_version"], "idempotency_key": "externally-executed-key",
    }, scope="test_apply")
    resumed = ExternalChangeGate(journal, client, governance.resources, gate.events, leases=gate.leases)
    assert await resumed.reconciler.reconcile_pending(run.run_id, {}) == []
    recovery, = journal.executions(run.run_id)
    assert recovery["status"] == "APPLIED" and recovery["pending_apply_id"] is None
    assert recovery["idempotency_key"] == "externally-executed-key"
    assert await resumed.reconciler.reconcile_pending(run.run_id, {}) == []
    assert (await client.call(resource, "af_inspect", {}))["current_version"] == "v2"


async def test_production_preview_draft_gate_and_ticket_receipt(tmp_path, monkeypatch, external_config):
    import json
    from types import SimpleNamespace

    from agentforge.control.controller import WorkflowController
    from agentforge.requirements.controller import RequirementController
    from agentforge.requirements.models import Repository, RepositoryDelivery

    _, governance = external_config
    gov = governance.model_copy(update={"prod_ticket_trigger": "on_pr_opened"})
    repo = tmp_path / "orders"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "commit", "--allow-empty", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    file = repo / ".agentforge" / "external-changes" / "TASK-001.yaml"
    file.parent.mkdir(parents=True)
    file.write_text(yaml.safe_dump({"external_changes": [{**_change(), "environment": "prod"}]}), encoding="utf-8")
    _git(repo, "add", ".agentforge")
    _git(repo, "commit", "-qm", "approved production declaration")
    head = _git(repo, "rev-parse", "HEAD")
    workflow = WorkflowController(repo)
    store = RequirementStore(tmp_path / "hub")
    store.save_project(BusinessProject(
        project_id="demo", name="Demo", external_resources=gov,
        repositories=[Repository(repo_id="orders", path=repo)],
    ))
    requirements = RequirementController(workflow, store)
    pr_link = "https://github.com/team/orders/pull/1"
    _git(repo, "remote", "add", "origin", "https://github.com/team/orders.git")
    template = _record()
    record = store.create(template.model_copy(update={
        "candidates": [template.candidates[0].model_copy(update={"path": repo, "base_commit_sha": base})],
        "run_ids": {"orders": "run_orders"},
        "deliveries": {"orders": RepositoryDelivery(
            mode="pr", source_branch="af/orders", target_branch="main", draft=True,
            commit_sha=head, pr_url=pr_link, delivered_at=utc_now_iso(),
        )},
    }))
    workflow.store.create_run(RunRecord(
        run_id="run_orders", project_id=workflow.default_project.project_id, run_slug="orders", entry_mode="standard",
        hitl_mode="standard", status="COMPLETED", orig_branch="main", base_commit_sha=base,
        integration_branch="af/orders", verified_commit_sha=head, created_at=utc_now_iso(), updated_at=utc_now_iso(),
    ))
    monkeypatch.setattr(requirements, "status", lambda _: SimpleNamespace(
        status="accepted", repositories=[SimpleNamespace(repo_id="orders", verified_commit_sha=head)],
    ))
    monkeypatch.setattr(requirements, "_queue_delivery_publications", lambda _: None)

    def remote_receipt(*_args, **_kwargs):
        return json.dumps({
            "state": "OPEN", "isDraft": False, "headRefOid": head, "mergeCommit": None,
            "baseRefName": "main", "url": pr_link, "number": 1, "headRefName": "af/orders",
            "isCrossRepository": False,
        })

    monkeypatch.setattr("agentforge.requirements._vcs.GitHubProvider._gh", remote_receipt)
    draft = await requirements.preview_production(record.requirement_id)
    assert not draft["eligible"]
    draft_plan, = draft["plans"]
    with pytest.raises(ValueError, match="ineligible"):
        await requirements.submit_production(
            record.requirement_id, draft_plan["prod_change_id"], draft_plan["approval_digest"], "test-user",
        )
    store.update(record.requirement_id, lambda row: setattr(row.deliveries["orders"], "draft", False))
    ready = await requirements.preview_production(record.requirement_id)
    assert ready["eligible"]
    approved, = [row for row in ready["plans"] if row["status"] == "PREVIEW"]
    receipt = await requirements.submit_production(
        record.requirement_id, approved["prod_change_id"], approved["approval_digest"], "test-user",
    )
    assert receipt["ticket_status"] == "pending_release"
    assert receipt["ticket_url"].startswith("https://mock.invalid/tickets/")
    retried = await requirements.submit_production(
        record.requirement_id, approved["prod_change_id"], approved["approval_digest"], "test-user",
    )
    assert retried["ticket_id"] == receipt["ticket_id"]
