"""Three-layer PromptAssembler (Role Instructions/Skills + Locked Protocol + Dynamic Payload)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

import yaml
from pydantic import ValidationError

from agentforge.config.roles import ResolvedRole
from agentforge.config.schema import RoleName
from agentforge.contracts.spec import QuestionsPayload
from agentforge.prompts.guidance import GUIDANCE


@dataclass(frozen=True)
class AssembledPrompt:
    """Structured 3-layer prompt keeping user-configurable instructions separate from locked protocol rules."""

    prompt_id: str
    protocol_block: str
    task_payload: str
    role_name: RoleName | None = None
    role_instructions: str = ""
    skills_block: str = ""
    guidance_block: str = ""

    def render(self) -> str:
        sections: list[str] = []
        if self.role_instructions.strip():
            sections.append(
                f"<role_instructions role=\"{self.role_name or 'default'}\">\n"
                f"{self.role_instructions.strip()}\n"
                "</role_instructions>"
            )
        if self.skills_block.strip():
            sections.append(
                f"<mounted_skills role=\"{self.role_name or 'default'}\">\n"
                f"{self.skills_block.strip()}\n"
                "</mounted_skills>"
            )
        if self.protocol_block.strip():
            sections.append(
                f"<protocol_constraints prompt_id=\"{self.prompt_id}\">\n"
                f"{self.protocol_block.strip()}\n"
                "</protocol_constraints>"
            )
        if self.guidance_block.strip():
            sections.append(
                f'<step_guidance prompt_id="{self.prompt_id}">\n'
                f"{self.guidance_block.strip()}\n"
                "</step_guidance>"
            )
        if self.task_payload.strip():
            sections.append(
                "<task_payload>\n"
                f"{self.task_payload.strip()}\n"
                "</task_payload>"
            )
        return "\n\n".join(sections)


def _render_role_instructions(role: ResolvedRole) -> str:
    parts: list[str] = []
    if role.prompt_text.strip():
        parts.append(role.prompt_text.strip())
    if role.rules:
        rule_lines = "\n".join(f"- {rule}" for rule in role.rules)
        parts.append(f"该角色必须遵守以下附加规则：\n{rule_lines}")
    return "\n\n".join(parts)


def _render_skills_block(role: ResolvedRole) -> str:
    if not role.skills:
        return ""
    blocks: list[str] = [
        f"以下规范由 AgentForge 按当前角色（{role.role_name}）显式挂载，执行本次任务时必须严格遵守："
    ]
    for sk in role.skills:
        header = f"### Skill: {sk.name} (scope={sk.scope}, sha256={sk.sha256[:12]})"
        ref_note = (
            f"\n（附带只读参考目录已挂载：`{sk.references_dir}`，需要细节时可直接只读查阅）"
            if sk.references_dir is not None
            else ""
        )
        blocks.append(f"{header}{ref_note}\n{sk.body}")
    return "\n\n".join(blocks)


def assemble_prompt(
    prompt_id: str,
    *,
    protocol: str,
    payload: str,
    role: ResolvedRole | None = None,
) -> AssembledPrompt:
    """Assemble a 3-layer prompt; user-configurable instructions never overwrite locked protocol constraints."""
    return AssembledPrompt(
        prompt_id=prompt_id,
        role_name=role.role_name if role is not None else None,
        role_instructions=_render_role_instructions(role) if role is not None else "",
        skills_block=_render_skills_block(role) if role is not None else "",
        protocol_block=protocol,
        guidance_block=GUIDANCE.get(prompt_id, ""),
        task_payload=payload,
    )


def summarize_diff_files(diff_text: str) -> list[tuple[str, int, int, int, int]]:
    """Extract (file_path, start_offset, end_offset, added_lines, removed_lines) from unified diff."""
    starts = [m.start() for m in re.finditer(r"(?m)^diff --git ", diff_text)]
    if not starts:
        return []
    entries: list[tuple[str, int, int, int, int]] = []
    for idx, start in enumerate(starts):
        end = starts[idx + 1] if idx + 1 < len(starts) else len(diff_text)
        chunk = diff_text[start:end]
        old_file: str | None = None
        new_file: str | None = None
        added = 0
        removed = 0
        for line in chunk.splitlines():
            if line.startswith("--- "):
                raw = line[4:].strip()
                if raw != "/dev/null":
                    old_file = raw[2:] if raw.startswith("a/") else raw
            elif line.startswith("+++ "):
                raw = line[4:].strip()
                if raw != "/dev/null":
                    new_file = raw[2:] if raw.startswith("b/") else raw
            elif line.startswith("+") and not line.startswith("+++"):
                added += 1
            elif line.startswith("-") and not line.startswith("---"):
                removed += 1
        path = new_file or old_file
        if not path:
            header = chunk.splitlines()[0]
            parts = header.split()
            if len(parts) >= 4:
                raw_b = parts[3]
                path = raw_b[2:] if raw_b.startswith("b/") else raw_b
            else:
                path = "(unknown)"
        entries.append((path, start, end, added, removed))
    return entries


def format_diff_for_prompt(diff_text: str, max_chars: int) -> str:
    """Include full diff when within budget; otherwise explicitly report truncation and list all changed files."""
    if len(diff_text) <= max_chars:
        return diff_text

    cutoff = diff_text.rfind("\n", 0, max_chars)
    if cutoff <= 0:
        cutoff = max_chars
    excerpt = diff_text[:cutoff]
    remaining = len(diff_text) - len(excerpt)

    files = summarize_diff_files(diff_text)
    manifest_lines: list[str] = []
    if files:
        manifest_lines.append(
            f"本次完整变更文件清单（共 {len(files)} 个文件，未完整展示的文件请务必使用 Read 工具阅读完整代码）："
        )
        for path, start, end, added, removed in files:
            if end <= cutoff:
                status = ""
            elif start < cutoff:
                status = " [部分截断，请用 Read 查看完整代码]"
            else:
                status = " [未在下方 Diff 中展示，请用 Read 查看完整代码]"
            manifest_lines.append(f"- `{path}` (+{added}/-{removed}){status}")

    notice_parts = [
        f"[注意：Diff 总长度 {len(diff_text)} 字符，超出内联上限（{max_chars} 字符），下方仅展示前 {len(excerpt)} 字符，已省略 {remaining} 字符。]",
        *manifest_lines,
        "",
        excerpt,
        f"\n... [Diff 已截断，剩余 {remaining} 字符已省略；请使用 Read 工具核查上方清单中的未完整展示文件]",
    ]
    return "\n".join(notice_parts)


def extract_json_block(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    for match in re.finditer(r"```(?:json|yaml)?\s*\n([\s\S]*?)```", text):
        block = match.group(1).strip()
        try:
            obj = json.loads(block)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            try:
                obj = yaml.safe_load(block)
                if isinstance(obj, dict):
                    return obj
            except yaml.YAMLError:
                continue
    return None


def extract_context_and_questions(text: str) -> tuple[str, QuestionsPayload]:
    """Split FR-S1-01 combined output into (repo-context.md, QuestionsPayload)."""
    marker = "===QUESTIONS_JSON==="
    if marker in text:
        ctx_md, q_part = text.split(marker, 1)
        data = extract_json_block(q_part) or {"questions": []}
        try:
            return ctx_md.strip(), QuestionsPayload.model_validate(data)
        except ValidationError:
            return ctx_md.strip(), QuestionsPayload(questions=[])

    data = extract_json_block(text)
    if data and "questions" in data:
        try:
            q_payload = QuestionsPayload.model_validate(data)
            return text.strip(), q_payload
        except ValidationError:
            pass
    return text.strip(), QuestionsPayload(questions=[])
