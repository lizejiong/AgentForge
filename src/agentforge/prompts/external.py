"""Prompt guidance for authoring tracked external change declarations."""

from agentforge.config.schema import AgentForgeConfig


def external_authoring_guidance(config: AgentForgeConfig, prompt_id: str) -> str:
    selected = config.project.external_resource_ids
    resources = [
        f"{name} ({resource.category})"
        for name, resource in config.external_resources.resources.items()
        if (resource.test or resource.prod) and (selected is None or name in selected)
    ]
    if not resources or not any(key in prompt_id.lower() for key in ("plan", "task", "rework", "fix")):
        return ""
    return (
        "\n\n## External change contract\n"
        f"Bound resources: {', '.join(resources)}.\n"
        "Plan ownership in external_change_targets using resource_id:target_object. "
        "A coding task writes only its .agentforge/external-changes/<task_id>.yaml declaration. "
        "Use a top-level external_changes list with change_id, resource_id, target_object, operation "
        "(create/update/delete/upsert/grant/revoke/migrate), change_type "
        "(sql_migration/configuration/permission/translation), environment (test/prod/both), "
        "summary, req_ids, ac_refs and payload_or_path ({path: tracked relative file} or {value: JSON data}). "
        "Place SQL in the normal repository migration directory. Use spec requirement and acceptance IDs. "
        "External changes are executed by the kernel after preview and approval. Keep credentials out of declarations."
    )
