"""基于 questionary 的终端交互式澄清问答与门禁审批。"""

from __future__ import annotations

import questionary
from rich.console import Console

from agentforge.contracts.spec import QuestionsArtifact
from agentforge.control.models import ClarifyAnswer, ClarifySubmission

console = Console()


def prompt_clarification_questions(q_art: QuestionsArtifact) -> ClarifySubmission:
    """使用上下键交互式渲染澄清问题并收集决策。"""
    answers: list[ClarifyAnswer] = []
    for q in q_art.questions:
        if q.options:
            choices = []
            default_choice = None
            for opt in q.options:
                rec_tag = " [推荐]" if opt.key == q.recommended_option else ""
                title = f"{opt.key}: {opt.label}{rec_tag}" + (f" — {opt.description}" if opt.description else "")
                c = questionary.Choice(title=title, value=opt.key)
                choices.append(c)
                if opt.key == q.recommended_option:
                    default_choice = c
            selected = questionary.select(
                f"[{q.id}] {q.question}",
                choices=choices,
                default=default_choice,
            ).ask()
            if selected is None:
                raise KeyboardInterrupt("用户取消了澄清问答")
            answers.append(ClarifyAnswer(question_id=q.id, selected_option=str(selected)))
        else:
            default_txt = q.recommended_option or ""
            ans = questionary.text(f"[{q.id}] {q.question}", default=default_txt).ask()
            if ans is None:
                raise KeyboardInterrupt("用户取消了澄清问答")
            answers.append(ClarifyAnswer(question_id=q.id, selected_option=str(ans)))
    return ClarifySubmission(answers=answers)


def prompt_hitl_decision(step_label: str, draft_paths: list[str]) -> tuple[str, str]:
    """在审批门禁询问用户：批准继续、附批注打回修订、或暂停手工修改草稿。"""
    console.print(f"\n[bold yellow]人工审批门禁（{step_label}）[/bold yellow]")
    if draft_paths:
        console.print("待审阅草稿路径（位于当前集成分支 Worktree 内）：")
        for p in draft_paths:
            console.print(f"  - {p}")
    action = questionary.select(
        "请选择操作：",
        choices=[
            questionary.Choice("批准并继续流转（离开前将重新执行完整校验）", value="approve"),
            questionary.Choice("附批注打回修订", value="reject"),
            questionary.Choice("暂留在此门禁（手工编辑草稿后再执行 `af approve`）", value="pause"),
        ],
    ).ask()
    if action is None or action == "pause":
        return "pause", ""
    if action == "reject":
        fb = questionary.text("请输入打回修改意见：").ask() or ""
        return "reject", fb
    return "approve", ""
