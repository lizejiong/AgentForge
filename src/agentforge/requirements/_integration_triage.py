"""Read-only cross-repository triage with deterministic external evidence."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from agentforge.adapters.base import ExitReason, TaskDelegation
from agentforge.adapters.runner import InvocationRunner
from agentforge.config.loader import build_role_resolver
from agentforge.contracts.base import to_strict_json_schema
from agentforge.kernel.git_manager import GitManager
from agentforge.kernel.store import EventLog, SqliteStateStore
from agentforge.prompts.analyst import build_integration_triage_prompt
from agentforge.requirements.models import (
    EvidenceAttachment,
    IntegrationTriagePayload,
    RequirementRecord,
)
from agentforge.requirements.prd import render_enterprise_prd


class RequirementIntegrationTriageMixin:
    async def _run_integration_triage(
        self,
        *,
        record: RequirementRecord,
        versions: dict[str, str],
        writable: list[str],
        references: list[str],
        description: str,
        logs: str,
        attachments: list[EvidenceAttachment],
        feedback_id: str,
        event_log: EventLog,
    ) -> IntegrationTriagePayload:
        if drift := await self._observe_external_test(record, "R-IntegrationTriage", require_lease=False):
            return IntegrationTriagePayload(
                classification="environment", root_cause_summary="External test evidence is stale",
                recommended_next_step="Restore the expected environment and rerun verification",
                external_drift=drift,
            )
        repositories = self._frozen_repositories(record)
        candidates_by_id = {c.repo_id: c for c in record.candidates}
        project_override = self._project_agent_override(record.project_id)
        role_resolver = build_role_resolver(
            None, project_agent_override=project_override,
            external_resources=self.store.get_project(record.project_id).external_resources,
        )
        resolved_role = role_resolver.resolve_for_step(
            "reviewer", entry_mode=record.entry_mode, step_key="R-IntegrationTriage", mode="read_only"
        )
        adapter = self.workflow.adapter_factory(resolved_role.cli)

        diff_sections: list[str] = []
        for repo_id in writable:
            base_sha = candidates_by_id[repo_id].base_commit_sha
            head_sha = versions[repo_id]
            try:
                git = GitManager(repositories[repo_id].path)
                diff_text = git.unified_diff(base_sha, head_sha, repositories[repo_id].path)
                if diff_text.strip():
                    diff_sections.append(f"### {repo_id} ({base_sha[:8]}..{head_sha[:8]})\n{diff_text[:5000]}")
            except Exception:
                diff_sections.append(f"### {repo_id} ({base_sha[:8]}..{head_sha[:8]})\n（无法生成 Diff，请直接查阅 repos/{repo_id} 源码）")

        plan_store = SqliteStateStore(self.store.db_path)
        runner = InvocationRunner(
            plan_store,
            self.store.root / "analysis",
            record.requirement_id,
            event_log=event_log,
        )
        with tempfile.TemporaryDirectory(prefix="af-int-triage-") as temp:
            workspace = Path(temp)
            subprocess.run(["git", "-C", str(workspace), "init", "--quiet"], check=True)
            if record.plan is not None:
                (workspace / "prd.md").write_text(
                    render_enterprise_prd(record, record.plan), encoding="utf-8"
                )
            if record.td_markdown.strip():
                (workspace / "td.md").write_text(record.td_markdown, encoding="utf-8")

            repos_dir = workspace / "repos"
            repos_dir.mkdir()
            for repo_id, sha in versions.items():
                self.validate_frozen_checkout(repositories[repo_id])
                self._export_commit(repositories[repo_id].path, sha, repos_dir / repo_id, read_only=True)

            raw_dir = self.store.root / "sources"
            image_paths: list[Path] = []
            image_hints: list[str] = []
            if attachments:
                img_dir = workspace / "feedback_images"
                img_dir.mkdir()
                for idx, att in enumerate(attachments, start=1):
                    src_file = raw_dir / att.sha256
                    if not src_file.is_file():
                        continue
                    ext = Path(att.name).suffix or ".png"
                    dst = img_dir / f"img_{idx}{ext}"
                    dst.write_bytes(src_file.read_bytes())
                    image_paths.append(dst)
                    image_hints.append(f"- `feedback_images/img_{idx}{ext}`（{att.name}）")

            assembled = build_integration_triage_prompt(
                record.title,
                writable_repos=writable,
                reference_repos=references,
                feedback_description=description,
                feedback_logs=logs,
                repo_diffs_summary="\n\n".join(diff_sections),
                image_hint=(
                    "用户附带的联调问题截图（请直接查看图片）：\n" + "\n".join(image_hints)
                    if image_hints
                    else ""
                ),
                role=resolved_role,
            )
            delegation = TaskDelegation(
                run_id=record.requirement_id,
                cycle=record.version,
                step_key=f"R-IntegrationTriage:{feedback_id}",
                mode="read_only",
                objective="Diagnose cross-repository integration failure and propose targeted repo fix plans",
                prompt=assembled.render(),
                workspace_path=workspace,
                workspace_commit_sha=record.candidates[0].base_commit_sha,
                output_dir=workspace,
                role_name=resolved_role.role_name,
                prompt_id=assembled.prompt_id,
                trigger_reason="integration_triage",
                model=resolved_role.model,
                reasoning_effort=resolved_role.reasoning_effort,
                skills_used=[s.name for s in resolved_role.skills],
                allowed_mcps=list(resolved_role.mcps),
                agent_env_allowlist=role_resolver.config.external_resources.agent_env_allowlist,
                mcp_governed=bool(role_resolver.config.external_resources.resources),
                read_only_dirs=resolved_role.read_only_skill_dirs,
                image_paths=image_paths,
                output_schema=to_strict_json_schema(IntegrationTriagePayload),
                timeout_sec=resolved_role.timeout_sec,
                max_budget_usd=resolved_role.max_budget_usd,
            )
            res = await runner.invoke(adapter, delegation)
            if res.record.exit_reason != ExitReason.SUCCEEDED:
                raise RuntimeError(
                    res.record.error_summary or f"Integration triage failed ({res.record.exit_reason.value})"
                )
            if res.structured_output is None:
                raise RuntimeError("Integration triage did not return structured JSON output.")
            payload = IntegrationTriagePayload.model_validate(res.structured_output)
            payload.external_drift = []
            valid_repos = set(writable) | set(references)
            writable_set = set(writable)
            sanitized_plans = [
                fp.model_copy(
                    update={"action": "no_change" if fp.repo_id not in writable_set else fp.action}
                )
                for fp in payload.fix_plans
                if fp.repo_id in valid_repos
            ]
            return payload.model_copy(
                update={
                    "affected_repos": [r for r in payload.affected_repos if r in valid_repos],
                    "fix_plans": sanitized_plans,
                }
            )
