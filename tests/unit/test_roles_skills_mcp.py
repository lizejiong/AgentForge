"""Unit tests for Configurable Roles (TD-AF-002): 4-layer config, Skills, Prompts, Adapters, MCP guards."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from agentforge.adapters.agy import AgyAdapter
from agentforge.adapters.base import (
    AdapterCapabilityError,
    CapabilityMatrix,
    ReadOnlyCapabilityError,
    TaskDelegation,
)
from agentforge.adapters.claude_code import ClaudeCodeAdapter
from agentforge.adapters.codex import CodexAdapter
from agentforge.adapters.runner import InvocationRunner
from agentforge.config.external import McpProviderConfig, ProjectExternalResource
from agentforge.config.loader import (
    build_role_resolver,
    load_global_agent_config,
    save_global_agent_config,
)
from agentforge.config.roles import ResolvedMcp, RoleResolver
from agentforge.config.schema import (
    AgentConfig,
    AgentDefaultsConfig,
    AgentForgeConfig,
    AgentOverrideConfig,
    RoleConfig,
    RoleOverrideConfig,
    SkillSettingsConfig,
)
from agentforge.config.skills import SkillLoader, SkillLoadError
from agentforge.control.controller import diagnose_roles
from agentforge.kernel.store import EventLog, SqliteStateStore, StepStateRecord, utc_now_iso
from agentforge.mcp_runtime.bridge import ProxyEndpoint
from agentforge.prompts.stage3 import build_code_review_prompt
from agentforge.requirements.models import BusinessProject, Repository
from tests.mocks.mock_adapter import MockAgentAdapter, MockResponse


def test_schema_forbids_legacy_fields_and_blocks_write_mcp_on_readonly_roles() -> None:
    with pytest.raises(ValidationError):
        AgentConfig.model_validate({"default_agent": "claude-code"})

    with pytest.raises(ValidationError):
        AgentConfig.model_validate({"review_agent": "codex"})

    with pytest.raises(ValidationError, match="Extra inputs"):
        AgentConfig.model_validate({"mcps": {
            "old": {"command": "python", "access": "read_only", "categories": ["wiki"],
                    "operations": {"af_kb_fetch": {"kind": "read"}}},
        }})

    for role in ("reviewer", "coder"):
        with pytest.raises(ValidationError, match="kernel-only"):
            AgentForgeConfig(agent=AgentConfig(roles={
                role: RoleConfig(resource_overrides={"docs": ["af_apply"]})
            }))
    with pytest.raises(ValidationError, match="Read-only role"):
        AgentForgeConfig(agent=AgentConfig(roles={
            "reviewer": RoleConfig(resource_overrides={"texts": ["af_translate"]})
        }))


def test_four_layer_config_inheritance_and_cross_cli_model_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    org_cfg_path = tmp_path / "org" / "org-config.yaml"
    org_cfg_path.parent.mkdir(parents=True)
    org_cfg_path.write_text(
        yaml.safe_dump(
            {
                "agent": {
                    "defaults": {
                        "cli": "claude-code",
                        "model": "claude-sonnet-4-6",
                        "reasoning_effort": "medium",
                    },
                    "roles": {
                        "planner": {"model": "claude-opus-4-6"},
                        "reviewer": {"cli": "codex"},  # switches CLI without setting model!
                    },
                },
                "profiles": {
                    "python": {
                        "agent": {
                            "roles": {
                                "testgen": {"model": "claude-haiku-4-5"},
                            }
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTFORGE_ORG_CONFIG", str(org_cfg_path))

    repo = tmp_path / "repo"
    (repo / ".agentforge").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (repo / ".agentforge" / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "agent": {
                    "roles": {
                        "fixer": {"model": "claude-haiku-4-5", "timeout_sec": 240},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    project_override = AgentOverrideConfig(
        roles={
            "auditor": RoleOverrideConfig(
                cli="codex",
                model="gpt-5.4",
                reasoning_effort="high",
                rules=["Check idempotency"],
            )
        }
    ).to_merge_dict()

    resolver = build_role_resolver(repo, project_agent_override=project_override)

    # coder inherits global defaults (same CLI -> inherits model & effort)
    coder = resolver.resolve("coder")
    assert coder.cli == "claude-code"
    assert coder.model == "claude-sonnet-4-6"
    assert coder.reasoning_effort == "medium"
    assert coder.source == "global"

    # planner overridden at global layer
    planner = resolver.resolve("planner")
    assert planner.cli == "claude-code"
    assert planner.model == "claude-opus-4-6"
    assert planner.field_sources["model"] == "global"

    # reviewer switched to codex without model -> MUST NOT leak claude-sonnet-4-6!
    reviewer = resolver.resolve("reviewer")
    assert reviewer.cli == "codex"
    assert reviewer.model is None
    assert reviewer.reasoning_effort is None

    # testgen came from python stack profile in org-config
    testgen = resolver.resolve("testgen")
    assert testgen.model == "claude-haiku-4-5"
    assert testgen.source == "global"

    # auditor came from business project override
    auditor = resolver.resolve("auditor")
    assert auditor.cli == "codex"
    assert auditor.model == "gpt-5.4"
    assert auditor.reasoning_effort == "high"
    assert auditor.rules == ("Check idempotency",)
    assert auditor.source == "project"

    # fixer came from repo config
    fixer = resolver.resolve("fixer")
    assert fixer.model == "claude-haiku-4-5"
    assert fixer.timeout_sec == 240
    assert fixer.source == "repo"


def test_cross_layer_cli_switch_requires_explicit_model_and_rejects_stale_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    org_cfg_path = tmp_path / "org" / "org-config.yaml"
    org_cfg_path.parent.mkdir(parents=True)
    org_cfg_path.write_text(
        yaml.safe_dump(
            {
                "agent": {
                    "roles": {
                        "reviewer": {"cli": "claude-code", "model": "claude-opus-4-6"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTFORGE_ORG_CONFIG", str(org_cfg_path))

    # Switching CLI at project layer without setting model -> fail-fast ValueError
    bad_override = AgentOverrideConfig(roles={"reviewer": RoleOverrideConfig(cli="codex")}).to_merge_dict()
    with pytest.raises(ValueError, match="切换了 CLI"):
        build_role_resolver(None, project_agent_override=bad_override)

    # Explicitly setting model=None (use target CLI default) -> allowed
    ok_default = AgentOverrideConfig(
        roles={"reviewer": RoleOverrideConfig(cli="codex", model=None)}
    ).to_merge_dict()
    resolved_default = build_role_resolver(None, project_agent_override=ok_default).resolve("reviewer")
    assert resolved_default.cli == "codex" and resolved_default.model is None

    # Explicitly setting new model -> allowed
    ok_new = AgentOverrideConfig(
        roles={"reviewer": RoleOverrideConfig(cli="codex", model="gpt-5.4")}
    ).to_merge_dict()
    resolved_new = build_role_resolver(None, project_agent_override=ok_new).resolve("reviewer")
    assert resolved_new.cli == "codex" and resolved_new.model == "gpt-5.4"


def test_global_agent_config_roundtrip_preserves_other_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    org_path = tmp_path / "hub" / "org-config.yaml"
    org_path.parent.mkdir(parents=True)
    org_path.write_text(
        yaml.safe_dump({"profiles": {"python": {"project": {"test": ["pytest"]}}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTFORGE_ORG_CONFIG", str(org_path))

    save_global_agent_config(
        AgentConfig(
            defaults=AgentDefaultsConfig(cli="codex", model="gpt-5.4"),
            roles={"fixer": RoleConfig(model="gpt-5.4-mini")},
        )
    )
    loaded = load_global_agent_config()
    assert loaded.defaults.cli == "codex"
    assert loaded.defaults.model == "gpt-5.4"
    assert loaded.roles["fixer"].model == "gpt-5.4-mini"

    raw = yaml.safe_load(org_path.read_text(encoding="utf-8"))
    assert raw["profiles"]["python"]["project"]["test"] == ["pytest"]


def test_business_project_agent_override_serialization_excludes_unset() -> None:
    proj = BusinessProject(
        project_id="pay",
        name="Payments",
        repositories=[Repository(repo_id="payment", path=Path("/tmp/payment"))],
        agent=AgentOverrideConfig(roles={"reviewer": RoleOverrideConfig(model="gpt-5.4")}),
    )
    dumped = json.loads(proj.model_dump_json())
    assert dumped["agent"] == {"roles": {"reviewer": {"model": "gpt-5.4"}}}
    reloaded = BusinessProject.model_validate(dumped)
    assert reloaded.agent is not None
    assert reloaded.agent.to_merge_dict() == {"roles": {"reviewer": {"model": "gpt-5.4"}}}


def test_skill_loader_priority_references_traversal_and_size_limits(tmp_path: Path) -> None:
    org_dir = tmp_path / "org"
    repo_dir = tmp_path / "repo"
    (org_dir / "skills" / "shared-style").mkdir(parents=True)
    (org_dir / "skills" / "shared-style" / "SKILL.md").write_text(
        "---\ndescription: Org style\n---\nOrg body", encoding="utf-8"
    )
    (repo_dir / ".agentforge" / "skills" / "shared-style" / "references").mkdir(parents=True)
    (repo_dir / ".agentforge" / "skills" / "shared-style" / "SKILL.md").write_text(
        "---\ndescription: Repo style\n---\nRepo body wins", encoding="utf-8"
    )
    (repo_dir / ".agentforge" / "skills" / "huge-skill").mkdir(parents=True)
    (repo_dir / ".agentforge" / "skills" / "huge-skill" / "SKILL.md").write_text(
        "x" * 600, encoding="utf-8"
    )

    loader = SkillLoader(
        settings=SkillSettingsConfig(max_chars_per_skill=500, max_total_chars=1000),
        repo_root=repo_dir,
        org_config_path=org_dir / "org-config.yaml",
    )
    sk = loader.load_skill("shared-style")
    assert sk.scope == "repo"
    assert sk.body == "Repo body wins"
    assert sk.description == "Repo style"
    assert sk.references_dir == (repo_dir / ".agentforge" / "skills" / "shared-style" / "references").resolve()

    with pytest.raises(ValueError, match="Invalid skill name"):
        loader.load_skill("../etc")

    with pytest.raises(SkillLoadError, match="exceeds max_chars_per_skill"):
        loader.load_skill("huge-skill")

    with pytest.raises(SkillLoadError, match="not found"):
        loader.load_skill("nonexistent-skill")


def test_prompt_assembler_three_layers_preserve_locked_protocol(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".agentforge" / "skills" / "sec-check").mkdir(parents=True)
    (repo / ".agentforge" / "skills" / "sec-check" / "SKILL.md").write_text(
        "Always check SQL parameterization.", encoding="utf-8"
    )
    cfg = AgentForgeConfig(
        agent=AgentConfig(
            roles={
                "reviewer": RoleConfig(
                    prompt="Focus on transactional safety.",
                    rules=["Verify idempotency keys on retries"],
                    skills=["sec-check"],
                )
            }
        )
    )
    resolved = RoleResolver(cfg, repo_root=repo).resolve("reviewer")
    assembled = build_code_review_prompt("diff --git a/a.py b/a.py\n+x=1", "Spec", "standard", role=resolved)
    rendered = assembled.render()

    assert assembled.prompt_id == "stage3.code_review"
    assert "<role_instructions role=\"reviewer\">" in rendered
    assert "Focus on transactional safety." in rendered
    assert "Verify idempotency keys on retries" in rendered
    assert "<mounted_skills role=\"reviewer\">" in rendered
    assert "Always check SQL parameterization." in rendered
    assert "<protocol_constraints prompt_id=\"stage3.code_review\">" in rendered
    assert "<task_payload>" in rendered


def test_adapters_model_effort_and_mcp_scoping_plans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCS_TOKEN", "secret-docs-tok")
    ro_mcp = ProxyEndpoint(
        name="af_docs", command="python", args=["-I", "-m", "agentforge.mcp_runtime.proxy", "docs"],
        allowed_tools=("af_kb_search",),
    )

    base_delegation = TaskDelegation(
        run_id="run_1",
        cycle=1,
        step_key="S3-CR",
        role_name="reviewer",
        prompt_id="stage3.code_review",
        mode="read_only",
        objective="Review",
        prompt="Check diff",
        workspace_path=tmp_path,
        workspace_commit_sha="a" * 40,
        output_dir=tmp_path,
        model="claude-opus-4-6",
        reasoning_effort="high",
    )

    # 1. Claude without MCP -> blocks mcp__* and passes --model / --effort
    cc = ClaudeCodeAdapter()
    p_cc_no_mcp = cc.build_plan(base_delegation, tmp_path / "cc_no_mcp")
    assert "--model" in p_cc_no_mcp.args and "claude-opus-4-6" in p_cc_no_mcp.args
    assert "--effort" in p_cc_no_mcp.args and "high" in p_cc_no_mcp.args
    assert "mcp__*" in p_cc_no_mcp.args[p_cc_no_mcp.args.index("--disallowedTools") + 1]

    # Claude with scoped MCP -> --strict-mcp-config + explicit tool allowlist
    deleg_with_mcp = TaskDelegation(**{**base_delegation.__dict__, "mcp_endpoints": [ro_mcp]})
    p_cc_mcp = cc.build_plan(deleg_with_mcp, tmp_path / "cc_mcp")
    assert "--strict-mcp-config" in p_cc_mcp.args
    cfg_file = Path(p_cc_mcp.args[p_cc_mcp.args.index("--mcp-config") + 1])
    mcp_json = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert "secret-docs-tok" not in json.dumps(mcp_json)
    assert mcp_json["mcpServers"]["af_docs"]["command"] == "python"
    assert "mcp__af_docs__af_kb_search" in p_cc_mcp.args[p_cc_mcp.args.index("--allowedTools") + 1]
    assert "mcp__*" not in p_cc_mcp.args[p_cc_mcp.args.index("--disallowedTools") + 1]

    # 2. Codex blocks global MCP in BOTH read_only and workspace_write when no MCPs configured
    cx = CodexAdapter()
    write_deleg = TaskDelegation(**{**base_delegation.__dict__, "mode": "workspace_write", "model": "gpt-5.4"})
    p_cx_write = cx.build_plan(write_deleg, tmp_path / "cx_write")
    assert "-c" in p_cx_write.args and "mcp_servers={}" in p_cx_write.args
    assert "-m" in p_cx_write.args and "gpt-5.4" in p_cx_write.args
    assert 'model_reasoning_effort="high"' in p_cx_write.args

    p_cx_mcp = cx.build_plan(deleg_with_mcp, tmp_path / "cx_mcp")
    mcp_arg = next(a for a in p_cx_mcp.args if a.startswith("mcp_servers="))
    assert "af_docs" in mcp_arg and "af_kb_search" in mcp_arg
    assert "secret-docs-tok" not in mcp_arg

    # 3. Agy passes --model and writes scoped mcpServers + allow rules
    agy = AgyAdapter()
    p_agy = agy.build_plan(deleg_with_mcp, tmp_path / "agy_mcp")
    try:
        assert "--model" in p_agy.args and "claude-opus-4-6" in p_agy.args
        s_path = Path(p_agy.args[p_agy.args.index("--settings") + 1])
        s_data = json.loads(s_path.read_text(encoding="utf-8"))
        assert "af_docs" in s_data["mcpServers"]
        assert "mcp(af_docs/af_kb_search)" in s_data["permissions"]["allow"]
    finally:
        agy.cleanup_plan(p_agy)


@pytest.mark.asyncio
async def test_runner_capability_guards_and_invocation_telemetry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SqliteStateStore(tmp_path / "state.db")
    runner = InvocationRunner(store=store, state_root=tmp_path, run_slug="run_test")

    # Guard: read_only step cannot mount write MCP even if manually constructed
    provider = McpProviderConfig(
        command="python", categories=["database"], operations={"af_apply": {"kind": "mutation"}},
    )
    write_mcp = ResolvedMcp(
        "db-write", provider, ProjectExternalResource(
            resource_id="db-write", provider_id="mock", category="database"
        ), ("af_apply",),
    )
    config_path = tmp_path / "org.yaml"
    config_path.write_text(yaml.safe_dump({"agent": {"mcps": {"mock": provider.model_dump(mode="json")}}}), encoding="utf-8")
    monkeypatch.setenv("AGENTFORGE_ORG_CONFIG", str(config_path))
    adapter = MockAgentAdapter(cli_name="claude-code")
    with pytest.raises(ReadOnlyCapabilityError, match="outside its mode"):
        await runner.invoke(
            adapter,
            TaskDelegation(
                run_id="r1",
                cycle=1,
                step_key="S3-CR",
                role_name="reviewer",
                mode="read_only",
                objective="Review",
                prompt="Hi",
                workspace_path=tmp_path,
                workspace_commit_sha="a" * 40,
                output_dir=tmp_path,
                allowed_mcps=[write_mcp],
            ),
        )

    # Guard: missing model_selection capability raises AdapterCapabilityError
    class _NoModelAdapter(MockAgentAdapter):
        async def detect_capabilities(self) -> CapabilityMatrix:
            caps = await super().detect_capabilities()
            return caps.model_copy(update={"model_selection": False})

    with pytest.raises(AdapterCapabilityError, match="model selection"):
        await runner.invoke(
            _NoModelAdapter(cli_name="no-model-cli"),
            TaskDelegation(
                run_id="r1",
                cycle=1,
                step_key="S2-Task:TASK-001",
                role_name="coder",
                mode="workspace_write",
                objective="Code",
                prompt="Hi",
                workspace_path=tmp_path,
                workspace_commit_sha="a" * 40,
                output_dir=tmp_path,
                model="some-model",
            ),
        )

    # Guard: missing reasoning_effort capability raises AdapterCapabilityError
    class _NoEffortAdapter(MockAgentAdapter):
        async def detect_capabilities(self) -> CapabilityMatrix:
            caps = await super().detect_capabilities()
            return caps.model_copy(update={"reasoning_effort": False})

    with pytest.raises(AdapterCapabilityError, match="reasoning_effort"):
        await runner.invoke(
            _NoEffortAdapter(cli_name="no-effort-cli"),
            TaskDelegation(
                run_id="r1",
                cycle=1,
                step_key="S3-CR",
                role_name="reviewer",
                mode="read_only",
                objective="Review",
                prompt="Hi",
                workspace_path=tmp_path,
                workspace_commit_sha="a" * 40,
                output_dir=tmp_path,
                reasoning_effort="high",
            ),
        )

    # Telemetry persistence: role_name, prompt_id, attempt, trigger_reason, model, skills_used, mcps_used
    ok_adapter = MockAgentAdapter(
        cli_name="codex",
        handler=lambda _d: MockResponse(text_output="ok", structured_output={"ok": True}, cost_usd=0.05),
    )
    res = await runner.invoke(
        ok_adapter,
        TaskDelegation(
            run_id="r1",
            cycle=1,
            step_key="S3-CR",
            role_name="reviewer",
            prompt_id="stage3.code_review",
            attempt=2,
            trigger_reason="schema_retry",
            model="gpt-5.4",
            reasoning_effort="high",
            skills_used=["security-checklist"],
            mode="read_only",
            objective="Review",
            prompt="Hi",
            workspace_path=tmp_path,
            workspace_commit_sha="a" * 40,
            output_dir=tmp_path,
        ),
    )
    assert res.record.role_name == "reviewer"
    assert res.record.prompt_id == "stage3.code_review"
    assert res.record.attempt == 2
    assert res.record.trigger_reason == "schema_retry"
    assert res.record.model == "gpt-5.4"
    invs = store.list_invocations("r1")
    assert len(invs) == 1
    assert invs[0]["role_name"] == "reviewer"
    assert invs[0]["prompt_id"] == "stage3.code_review"
    assert invs[0]["attempt"] == 2
    assert invs[0]["trigger_reason"] == "schema_retry"
    assert invs[0]["model"] == "gpt-5.4"
    assert invs[0]["skills_used"] == ["security-checklist"]


def test_diagnose_roles_detects_missing_skill_and_unauthenticated_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENTFORGE_ORG_CONFIG", raising=False)
    monkeypatch.setenv("AGENTFORGE_HUB", str(tmp_path / "hub"))
    repo = tmp_path / "repo"
    (repo / ".agentforge").mkdir(parents=True)
    (repo / ".agentforge" / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "agent": {
                    "defaults": {"cli": "claude-code", "model": "claude-sonnet-4-6"},
                    "roles": {
                        "reviewer": {"cli": "codex", "skills": ["missing-skill"]},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    adapters = [
        CapabilityMatrix(
            cli_name="claude-code",
            cli_version="1.0",
            installed=True,
            authenticated=True,
            auth_detail="ok",
            read_only_enforced=True,
            structured_output=True,
            session_resume=True,
            stream_progress=True,
            cost_telemetry=True,
            model_selection=True,
            reasoning_effort=True,
            mcp_scoping=True,
        ),
        CapabilityMatrix(
            cli_name="codex",
            cli_version="1.0",
            installed=True,
            authenticated=False,
            auth_detail="not logged in",
            read_only_enforced=True,
            structured_output=True,
            session_resume=True,
            stream_progress=True,
            cost_telemetry=True,
            model_selection=True,
            reasoning_effort=True,
            mcp_scoping=True,
        ),
    ]
    diags = {d.role_name: d for d in diagnose_roles(repo, adapters)}
    assert diags["coder"].ready is True
    assert diags["reviewer"].ready is False
    assert any("missing-skill" in e for e in diags["reviewer"].errors)
    assert any("认证未通过（not logged in）" in e for e in diags["reviewer"].errors)


def test_step_state_session_fingerprint_downgrades_on_role_drift(tmp_path: Path) -> None:
    from agentforge.config.roles import ResolvedRole
    from agentforge.kernel.artifacts import ArtifactManager
    from agentforge.kernel.command_runner import CommandRunner
    from agentforge.kernel.git_manager import GitManager
    from agentforge.kernel.store import RunRecord
    from agentforge.stages.context import StageContext

    store = SqliteStateStore(tmp_path / "state.db")
    event_log = EventLog(tmp_path / "events.jsonl", run_id="run_fp")
    store.upsert_step(
        StepStateRecord(
            run_id="run_fp",
            cycle=1,
            step_key="S2-Plan",
            stage="stage2",
            status="RUNNING",
            session_id="sess_old",
            session_fingerprint="claude-code|claude-sonnet-4-6||",
            updated_at=utc_now_iso(),
        )
    )
    run = RunRecord(
        run_id="run_fp",
        project_id="p1",
        run_slug="slug",
        entry_mode="lite",
        hitl_mode="auto",
        status="RUNNING",
        orig_branch="main",
        base_commit_sha="a" * 40,
        integration_branch="af/slug",
        created_at=utc_now_iso(),
        updated_at=utc_now_iso(),
    )
    ctx = StageContext(
        run=run,
        repo_root=tmp_path,
        integration_dir=tmp_path,
        config=AgentForgeConfig(),
        store=store,
        git=GitManager(tmp_path),
        artifacts=ArtifactManager(tmp_path, "slug"),
        runner=InvocationRunner(store=store, state_root=tmp_path, run_slug="slug"),
        cmd_runner=CommandRunner(),
        event_log=event_log,
    )

    same_role = ResolvedRole(role_name="planner", cli="claude-code", model="claude-sonnet-4-6")
    sid, downgraded = ctx.check_session_resume("S2-Plan", same_role, "sess_old")
    assert sid == "sess_old" and downgraded is False

    new_role = ResolvedRole(role_name="planner", cli="codex", model="gpt-5.4")
    sid2, downgraded2 = ctx.check_session_resume("S2-Plan", new_role, "sess_old")
    assert sid2 is None and downgraded2 is True
    events = event_log.read_since(0)
    assert any(e.event_type == "invocation.session_downgraded" for e in events)
