"""Structured 3-layer prompts package for AgentForge."""

from agentforge.prompts.analyst import (
    build_impact_selection_prompt,
    build_repair_dependencies_prompt,
    build_repair_plan_prompt,
    build_requirement_plan_prompt,
)
from agentforge.prompts.assembler import (
    AssembledPrompt,
    assemble_prompt,
    extract_context_and_questions,
    extract_json_block,
    format_diff_for_prompt,
    summarize_diff_files,
)
from agentforge.prompts.stage2 import (
    build_merge_conflict_prompt,
    build_plan_dag_prompt,
    build_req_context_prompt,
    build_rework_prompt,
    build_task_coding_prompt,
)
from agentforge.prompts.stage3 import (
    build_audit_prompt,
    build_code_review_prompt,
    build_fix_finding_prompt,
    build_rereview_prompt,
    build_testgen_prompt,
    build_triage_prompt,
)

__all__ = [
    "AssembledPrompt",
    "assemble_prompt",
    "build_audit_prompt",
    "build_code_review_prompt",
    "build_fix_finding_prompt",
    "build_impact_selection_prompt",
    "build_merge_conflict_prompt",
    "build_plan_dag_prompt",
    "build_repair_dependencies_prompt",
    "build_repair_plan_prompt",
    "build_req_context_prompt",
    "build_requirement_plan_prompt",
    "build_rereview_prompt",
    "build_rework_prompt",
    "build_task_coding_prompt",
    "build_testgen_prompt",
    "build_triage_prompt",
    "extract_context_and_questions",
    "extract_json_block",
    "format_diff_for_prompt",
    "summarize_diff_files",
]
