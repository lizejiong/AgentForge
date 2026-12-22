"""Explicit approval, rejection and recovery for version-bound external plans."""

from __future__ import annotations

from agentforge.control.models import ControlResult, FrozenRunSpec
from agentforge.kernel.external_store import ExternalStore
from agentforge.kernel.redactor import redact_text


class ExternalRunActionsMixin:
    @staticmethod
    def load_external_policy(hub_root, requirement_id: str):
        from agentforge.requirements._external_store import current_project_governance

        return current_project_governance(hub_root, requirement_id)

    @staticmethod
    def external_run_metadata(frozen: FrozenRunSpec) -> dict:
        if frozen.external_resources is None:
            return {}
        return {
            "external_resources": frozen.external_resources.model_dump(mode="json"),
            "external_hub_root": frozen.external_hub_root,
            "external_req_ids": frozen.external_req_ids,
            "external_ac_ids": frozen.external_ac_ids,
        }

    def external_state(self, run_id: str) -> dict:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        engine = self._engine_for_run(run)
        config = engine._role_resolver(engine.load_run_meta(run.run_slug)).config
        inputs = {}
        for name, resource in config.external_resources.resources.items():
            scope = config.agent.mcps[resource.provider_id].credentials.get("test_apply")
            if scope and scope.allow_ephemeral_prompt:
                inputs[name] = scope.env_vars
        journal = ExternalStore(self.store.db_path)
        return {
            "plans": journal.plans(run_id), "executions": journal.executions(run_id),
            "action": run.pause_context.get("kind", ""), "approval_digest": run.pause_context.get("approval_digest", ""),
            "observations": run.pause_context.get("external_drift", []),
            "credential_inputs": inputs,
        }

    async def decide_external(
        self, run_id: str, *, action: str, actor: str, digest: str = "",
        feedback: str = "", credentials: dict[str, dict[str, str]] | None = None, background: bool = False,
    ) -> ControlResult:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        kind = run.pause_context.get("kind", "")
        if run.status != "PAUSED_HITL" or not kind.startswith("external_"):
            raise ValueError("Run is not waiting on an external gate")
        if action in {"approve", "reject"}:
            if kind != "external_change_approval" or not digest or digest != run.pause_context.get("approval_digest"):
                raise ValueError("The external preview changed. Refresh its diff before deciding.")
            if action == "reject" and not feedback.strip():
                raise ValueError("Describe the changes required before approval")
        elif action != "retry" or kind == "external_change_approval":
            raise ValueError("An explicit approval decision is required")
        extra = {
            "external_actor": redact_text(actor),
            "external_approval_digest": digest if action != "retry" else "",
            "external_rejected_reason": redact_text(feedback) if action == "reject" else "",
            "external_credentials": credentials or {},
        }
        if background:
            self.launch_background(run_id, extra_state=extra, proceed_from_hitl=True)
            return ControlResult(ok=True, run_id=run_id, status="RUNNING", message="External gate is resuming.")
        updated = await self.execute_run(run_id, extra_state=extra, proceed_from_hitl=True)
        return ControlResult(
            ok=True, run_id=run_id, status=updated.status,
            message=updated.pause_context.get("message", updated.status),
        )
