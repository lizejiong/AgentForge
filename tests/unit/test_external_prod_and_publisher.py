"""Unit tests for production ticket qualification, revise disposition, and ArtifactPublisher outbox."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agentforge.config.external import McpProviderConfig, ProjectExternalGovernanceConfig
from agentforge.control.controller import WorkflowController
from agentforge.kernel.store import RunRecord, utc_now_iso
from agentforge.requirements._publisher import ArtifactPublisher, enqueue_publications
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.models import (
    BusinessProject,
    DeliveryPlan,
    Repository,
    RepositoryDelivery,
    RequirementRecord,
)
from agentforge.requirements.store import RequirementStore


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(cwd), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
        text=True, stderr=subprocess.DEVNULL,
    ).strip()


def _change(value=15, *, env="prod"):
    return {
        "change_id": "CH-1", "resource_id": "settings", "target_object": "refund.limit",
        "operation": "update", "change_type": "configuration", "environment": env,
        "summary": "Update refund limit", "req_ids": ["REQ-X"], "ac_refs": ["AC-X"],
        "payload_or_path": {"value": value},
    }


def _record(*, version=1, previous=None, entry_mode="standard", classification="internal") -> RequirementRecord:
    return RequirementRecord(
        requirement_id=f"req_{version}", lineage_id="lineage_1", title="Refund limit",
        project_id="demo", entry_mode=entry_mode, data_classification=classification,
        created_at=utc_now_iso(), candidates=[{
            "repo_id": "orders", "path": ".", "base_ref": "main", "base_commit_sha": "a" * 40, "role": "write",
        }], sources=[], approved_at=utc_now_iso(), version=version, previous_requirement_id=previous,
        td_markdown="INTERNAL TD SECRET DETAILS",
        plan=DeliveryPlan.model_validate({
            "goal": "Support a refund limit",
            "repositories": [{"repo_id": "orders", "role": "write", "scope": "Orders"}],
            "requirements": [{"id": "REQ-X", "title": "Refund limit", "description": "Add a limit", "repo_ids": ["orders"]}],
            "acceptance": [{"id": "AC-X", "description": "Authorized refund succeeds", "scope": "repository",
                            "req_ids": ["REQ-X"], "repo_ids": ["orders"]}],
        }),
    )


def _setup_org(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, extra_args: list[str] | None = None) -> McpProviderConfig:
    kinds = {
        "af_kb_fetch": "read", "af_kb_search": "read", "af_inspect": "read", "af_translate": "stateless",
        "af_plan": "mutation", "af_apply": "mutation", "af_rollback": "mutation",
        "af_get_apply_status": "read", "af_acquire_lease": "mutation", "af_release_lease": "mutation",
        "af_publish": "mutation",
    }
    provider = McpProviderConfig(
        command=sys.executable,
        args=["-I", "-m", "agentforge.mcp_runtime.mock_server", "--state", str(tmp_path / "mock.db"), *(extra_args or [])],
        categories=["wiki", "rag", "config_center"], supports_lease=True,
        operations={tool: {"kind": kind} for tool, kind in kinds.items()},
    )
    path = tmp_path / "org.yaml"
    path.write_text(yaml.safe_dump({"agent": {"mcps": {"mock": provider.model_dump(mode="json")}}}), encoding="utf-8")
    monkeypatch.setenv("AGENTFORGE_ORG_CONFIG", str(path))
    return provider


async def test_prod_on_pr_merged_revise_disposition_and_crash_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_org(tmp_path, monkeypatch)
    gov = ProjectExternalGovernanceConfig.model_validate({
        "prod_ticket_trigger": "on_pr_merged",
        "resources": {
            "settings": {
                "resource_id": "settings", "provider_id": "mock", "category": "config_center",
                "prod": {"physical_target_key": "mock://prod/settings"},
            },
        },
    })
    repo = tmp_path / "orders"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "commit", "--allow-empty", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    decl = repo / ".agentforge" / "external-changes" / "TASK-001.yaml"
    decl.parent.mkdir(parents=True)
    decl.write_text(yaml.safe_dump({"external_changes": [_change()]}), encoding="utf-8")
    _git(repo, "add", ".agentforge")
    _git(repo, "commit", "-qm", "prod decl")
    head = _git(repo, "rev-parse", "HEAD")

    workflow = WorkflowController(repo)
    store = RequirementStore(tmp_path / "hub")
    store.save_project(BusinessProject(
        project_id="demo", name="Demo", external_resources=gov,
        repositories=[Repository(repo_id="orders", path=repo)],
    ))
    requirements = RequirementController(workflow, store)
    pr_link = "https://github.com/team/orders/pull/10"
    _git(repo, "remote", "add", "origin", "https://github.com/team/orders.git")
    template = _record()
    rec1 = store.create(template.model_copy(update={
        "candidates": [template.candidates[0].model_copy(update={"path": repo, "base_commit_sha": base})],
        "run_ids": {"orders": "run_1"},
        "deliveries": {"orders": RepositoryDelivery(
            mode="merge", source_branch="af/orders", target_branch="main", draft=False,
            commit_sha=head, pr_url="", delivered_at=utc_now_iso(),
        )},
    }))
    workflow.store.create_run(RunRecord(
        run_id="run_1", project_id=workflow.default_project.project_id, run_slug="orders",
        entry_mode="standard", hitl_mode="standard", status="COMPLETED", orig_branch="main",
        base_commit_sha=base, integration_branch="af/orders", verified_commit_sha=head,
        created_at=utc_now_iso(), updated_at=utc_now_iso(),
    ))
    monkeypatch.setattr(requirements, "status", lambda _id: SimpleNamespace(
        status="accepted", repositories=[SimpleNamespace(repo_id="orders", verified_commit_sha=head)],
    ))
    monkeypatch.setattr(requirements, "_queue_delivery_publications", lambda _id: None)

    pr_payload = {"state": "OPEN", "isDraft": False, "headRefOid": head, "mergeCommit": None,
                  "baseRefName": "main", "url": pr_link, "number": 10, "headRefName": "af/orders",
                  "isCrossRepository": False}

    def fake_gh(*_args, **_kwargs):
        return json.dumps(pr_payload)

    monkeypatch.setattr("agentforge.requirements._vcs.GitHubProvider._gh", fake_gh)

    # Local merge (not PR) is ineligible
    local_merge = await requirements.preview_production(rec1.requirement_id)
    assert not local_merge["eligible"]

    # OPEN PR is ineligible under on_pr_merged
    store.update(rec1.requirement_id, lambda r: r.deliveries.__setitem__("orders", RepositoryDelivery(
        mode="pr", source_branch="af/orders", target_branch="main", draft=False,
        commit_sha=head, pr_url=pr_link, delivered_at=utc_now_iso(),
    )))
    open_pr = await requirements.preview_production(rec1.requirement_id)
    assert not open_pr["eligible"]

    # A legal archive commit can be the actual remote head while the verified
    # commit remains the business acceptance snapshot. Legacy rows without the
    # head field still require proof of the full archive chain.
    archive = repo / ".agentforge/runs/orders/verify/acceptance-report.md"
    archive.parent.mkdir(parents=True)
    archive.write_text("Verified acceptance", encoding="utf-8")
    _git(repo, "add", str(archive))
    _git(repo, "commit", "-qm", "archive", "-m", "AgentForge-Commit-Kind: report-archive")
    archive_sha = _git(repo, "rev-parse", "HEAD")
    pr_payload["state"] = "MERGED"
    pr_payload["mergeCommit"] = {"oid": "f" * 40}
    pr_payload["headRefOid"] = archive_sha
    legacy = await requirements._prod_qualification(store.get(rec1.requirement_id), store.get_project("demo"))
    assert legacy["eligible"] and legacy["prs"]["orders"]["head_commit"] == archive_sha

    store.update(rec1.requirement_id, lambda row: setattr(row.deliveries["orders"], "head_commit_sha", archive_sha))
    # The remote receipt may not drift to another SHA, even if a recorded
    # verified SHA remains unchanged.
    pr_payload["headRefOid"] = head
    stale = await requirements._prod_qualification(store.get(rec1.requirement_id), store.get_project("demo"))
    assert not stale["eligible"]
    pr_payload["headRefOid"] = archive_sha
    merged_preview = await requirements.preview_production(rec1.requirement_id)
    assert merged_preview["eligible"]
    plan1, = [r for r in merged_preview["plans"] if r["status"] == "PREVIEW"]
    ticket1 = await requirements.submit_production(
        rec1.requirement_id, plan1["prod_change_id"], plan1["approval_digest"], "release-mgr",
    )
    assert ticket1["status"] == "TICKET_CREATED" and ticket1["ticket_status"] == "ready"

    # Revise v1 -> v2: v1 TICKET_CREATED requires explicit disposition before v2 can submit
    rec2 = requirements.revise(rec1.requirement_id)
    decl.write_text(yaml.safe_dump({"external_changes": [_change(25)]}), encoding="utf-8")
    _git(repo, "add", ".agentforge")
    _git(repo, "commit", "-qm", "prod decl v2")
    head2 = _git(repo, "rev-parse", "HEAD")
    workflow.store.create_run(RunRecord(
        run_id="run_2", project_id=workflow.default_project.project_id, run_slug="orders-v2",
        entry_mode="standard", hitl_mode="standard", status="COMPLETED", orig_branch="main",
        base_commit_sha=head, integration_branch="af/orders-v2", verified_commit_sha=head2,
        created_at=utc_now_iso(), updated_at=utc_now_iso(),
    ))
    store.update(rec2.requirement_id, lambda r: (
        setattr(r, "approved_at", utc_now_iso()),
        setattr(r, "run_ids", {"orders": "run_2"}),
        r.deliveries.__setitem__("orders", RepositoryDelivery(
            mode="pr", source_branch="af/orders-v2", target_branch="main", draft=False,
            commit_sha=head2, pr_url=pr_link, delivered_at=utc_now_iso(),
        )),
    ))
    pr_payload["headRefOid"] = head2
    pr_payload["headRefName"] = "af/orders-v2"
    monkeypatch.setattr(requirements, "status", lambda _id: SimpleNamespace(
        status="accepted", repositories=[SimpleNamespace(repo_id="orders", verified_commit_sha=head2)],
    ))
    v2_blocked = await requirements.preview_production(rec2.requirement_id)
    assert not v2_blocked["eligible"]
    assert any("needs resolution" in issue for issue in v2_blocked["issues"])
    assert len(v2_blocked["previous_tickets"]) == 1

    requirements.dispose_production_ticket(rec2.requirement_id, plan1["prod_change_id"], "incremental_needed", "release-mgr")

    # Simulate crash_after_apply during v2 ticket submit -> reconciles to TICKET_CREATED without duplicate
    gov_crash = gov.model_copy(deep=True)
    gov_crash.resources["settings"].prod.params["apply_mode"] = "crash_after_apply"
    store.save_project(store.get_project("demo").model_copy(update={"external_resources": gov_crash}))
    v2_ready = await requirements.preview_production(rec2.requirement_id)
    assert v2_ready["eligible"]
    plan2, = [r for r in v2_ready["plans"] if r["status"] == "PREVIEW"]
    crashed = await requirements.submit_production(
        rec2.requirement_id, plan2["prod_change_id"], plan2["approval_digest"], "release-mgr",
    )
    assert crashed["status"] == "UNKNOWN_PENDING_RECONCILE" and crashed["pending_apply_id"] is not None

    # Reconcile on retry resolves original key directly to TICKET_CREATED
    recovered = await requirements.submit_production(
        rec2.requirement_id, plan2["prod_change_id"], plan2["approval_digest"], "release-mgr",
    )
    assert recovered["status"] == "TICKET_CREATED" and recovered["pending_apply_id"] is None


async def test_publisher_policy_block_recovery_supersede_lease_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_org(tmp_path, monkeypatch)
    bad_gov = ProjectExternalGovernanceConfig.model_validate({"resources": {
        "wiki": {
            "resource_id": "wiki", "provider_id": "mock", "category": "wiki",
            "publication": {"enabled": True, "destination_acl": "", "data_classification": "public"},
        },
        "rag": {
            "resource_id": "rag", "provider_id": "mock", "category": "rag",
            "publication": {"enabled": True, "destination_acl": "team:other", "data_classification": "internal"},
        },
    }})
    store = RequirementStore(tmp_path / "hub")
    project = store.save_project(BusinessProject(project_id="demo", name="Demo", external_resources=bad_gov))
    workflow = WorkflowController(tmp_path)
    controller = RequirementController(workflow, store)
    publisher = ArtifactPublisher(store)

    # lite and verify modes never auto-enqueue
    lite_rec = store.create(_record(version=10, entry_mode="lite"))
    verify_rec = store.create(_record(version=11, entry_mode="verify"))
    with store.connect(write=True) as conn:
        enqueue_publications(conn, lite_rec, project, "on_spec_frozen")
        enqueue_publications(conn, verify_rec, project, "on_delivery_accepted")
    assert publisher.rows(lite_rec.requirement_id) == []
    assert publisher.rows(verify_rec.requirement_id) == []

    # Enqueue with empty ACL + lower classification -> BLOCKED_POLICY with empty payload (no leak)
    rec1 = store.create(_record(version=1, classification="internal"))
    with store.connect(write=True) as conn:
        enqueue_publications(conn, rec1, project, "on_spec_frozen")
    blocked_row, = publisher.rows(rec1.requirement_id)
    assert blocked_row["status"] == "BLOCKED_POLICY"
    assert blocked_row["payload_markdown"] == ""

    # Fix project policy and call retry_publication -> enqueues v2, supersedes v1, publishes v2!
    fixed_gov = ProjectExternalGovernanceConfig.model_validate({"resources": {
        "wiki": {
            "resource_id": "wiki", "provider_id": "mock", "category": "wiki",
            "publication": {"enabled": True, "destination_acl": "team:demo", "data_classification": "internal"},
        },
    }})
    project = store.save_project(BusinessProject(project_id="demo", name="Demo", external_resources=fixed_gov))
    rows_after_retry = await controller.retry_publication(rec1.requirement_id, blocked_row["pub_id"])
    by_ver = {row["pub_version"]: row for row in rows_after_retry}
    assert by_ver[1]["status"] == "SUPERSEDED"
    assert by_ver[2]["status"] == "PUBLISHED"
    assert "INTERNAL TD SECRET DETAILS" not in by_ver[2]["payload_markdown"]

    # Live destination ACL mismatch during _send -> BLOCKED_POLICY even when enqueue allowed it
    mismatch_gov = ProjectExternalGovernanceConfig.model_validate({"resources": {
        "wiki": {
            "resource_id": "wiki", "provider_id": "mock", "category": "wiki",
            "test": {"physical_target_key": "wiki://live", "params": {"acl_scope": "team:restricted"}},
            "publication": {"enabled": True, "destination_acl": "team:demo", "data_classification": "internal"},
        },
    }})
    project = store.save_project(BusinessProject(project_id="demo", name="Demo", external_resources=mismatch_gov))
    rec2 = store.create(_record(version=2, previous=rec1.requirement_id))
    with store.connect(write=True) as conn:
        enqueue_publications(conn, rec2, project, "on_spec_frozen")
    await publisher.flush_for_requirement(rec2.requirement_id)
    live_blocked, = publisher.rows(rec2.requirement_id)
    assert live_blocked["status"] == "BLOCKED_POLICY"

    # Expired PUBLISHING lease takeover + v1 late retry turned SUPERSEDED when v3 queued
    ok_gov = ProjectExternalGovernanceConfig.model_validate({"resources": {
        "wiki": {
            "resource_id": "wiki", "provider_id": "mock", "category": "wiki",
            "publication": {
                "enabled": True, "destination_acl": "team:demo", "data_classification": "internal",
                "allow_full_td": True,
            },
        },
    }})
    project = store.save_project(BusinessProject(project_id="demo", name="Demo", external_resources=ok_gov))
    rec3 = store.create(_record(version=3, previous=rec2.requirement_id))
    with store.connect(write=True) as conn:
        enqueue_publications(conn, rec3, project, "on_spec_frozen")
        # Simulate crashed worker holding an expired PUBLISHING lease on rec3 and a late PENDING older version
        conn.execute(
            "UPDATE external_publications SET status='PUBLISHING', lease_owner='dead', lease_expires_at=? WHERE requirement_id=?",
            (time.time() - 60, rec3.requirement_id),
        )
        conn.execute(
            "UPDATE external_publications SET status='FAILED', retry_count=1, next_retry_at=? WHERE requirement_id=?",
            (time.time() - 60, rec2.requirement_id),
        )
    await publisher.deliver_one()
    rec3_row, = publisher.rows(rec3.requirement_id)
    rec2_row, = publisher.rows(rec2.requirement_id)
    assert rec3_row["status"] == "PUBLISHED"
    assert "INTERNAL TD SECRET DETAILS" in rec3_row["payload_markdown"]
    assert rec2_row["status"] == "SUPERSEDED"

    # CLI flush timeout leaves task durable without failing caller
    _setup_org(tmp_path, monkeypatch, extra_args=["--delay-tool", "af_publish", "--delay", "5"])
    rec4 = store.create(_record(version=4, previous=rec3.requirement_id))
    with store.connect(write=True) as conn:
        enqueue_publications(conn, rec4, project, "on_spec_frozen")
    await publisher.flush_for_requirement(rec4.requirement_id, timeout_sec=0.3)
    with closing(sqlite3.connect(store.db_path)) as conn:
        status, = conn.execute(
            "SELECT status FROM external_publications WHERE requirement_id=?", (rec4.requirement_id,),
        ).fetchone()
    assert status == "PENDING"
