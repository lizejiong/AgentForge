"""CLI entry points for requirement delivery."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import typer
import yaml
from pydantic import BaseModel

from agentforge.control.controller import WorkflowController
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.models import (
    BusinessProject,
    DeliveryPlan,
    IntegrationEvidence,
    RequirementRequest,
)

app = typer.Typer(help="导入资料、规划跨仓需求、派发单仓运行与整体验收。")


def _controller() -> RequirementController:
    return RequirementController(WorkflowController(Path.cwd()))


def _read(path: Path) -> object:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _show(model: BaseModel) -> None:
    typer.echo(model.model_dump_json(indent=2))


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except (KeyError, ValueError, OSError, RuntimeError, yaml.YAMLError) as exc:
        raise typer.BadParameter(str(exc)) from exc


@app.command("project")
def save_project(manifest: Path) -> None:
    """登记业务项目和它的本地 Git 仓库（YAML 或 JSON）。"""
    with _errors():
        project = BusinessProject.model_validate(_read(manifest))
        for repo in project.repositories:
            if not repo.path.is_absolute():
                repo.path = manifest.resolve().parent / repo.path
        _show(_controller().save_project(project))


@app.command()
def create(manifest: Path, doc: list[Path] = typer.Option([], "--doc", "-d")) -> None:
    """导入需求描述和文档，可以重复指定 --doc。"""
    with _errors():
        request = RequirementRequest.model_validate(_read(manifest))
        _show(_controller().create(request, [(p.name, p.read_bytes()) for p in doc]))


@app.command()
def analyze(
    requirement_id: str,
    feedback: str = typer.Option("", "--feedback", "-f", help="审阅修改意见（用于修订已有 PRD 草稿）"),
) -> None:
    """只读分析候选仓库及需求资料，输出统一标准多仓 PRD 计划。"""
    with _errors():
        record = asyncio.run(_controller().analyze(requirement_id, feedback=feedback))
        assert record.plan is not None
        _show(record.plan)


@app.command()
def approve(requirement_id: str, plan: Path | None = typer.Option(None)) -> None:
    """确认计划、仓库角色、基准提交和验收标准。"""
    with _errors():
        controller = _controller()
        selected = (
            DeliveryPlan.model_validate(_read(plan))
            if plan
            else controller.store.get(requirement_id).plan
        )
        if selected is None:
            raise ValueError("Generate the plan with `af requirement analyze` or provide --plan.")
        _show(controller.approve(requirement_id, selected))


@app.command()
def run(requirement_id: str) -> None:
    """按依赖派发待执行的子 Run。"""
    with _errors():
        controller = _controller()
        asyncio.run(controller.advance(requirement_id))
        snapshot = controller.status(requirement_id)
        _show(snapshot)
        if snapshot.status == "blocked":
            raise typer.Exit(1)


@app.command()
def status(requirement_id: str) -> None:
    """查看子 Run 和联调验收状态。"""
    with _errors():
        _show(_controller().status(requirement_id))


@app.command()
def revise(requirement_id: str) -> None:
    """从已批准的规格创建新的需求草稿。"""
    with _errors():
        _show(_controller().revise(requirement_id))


@app.command()
def test(requirement_id: str, ac_id: str) -> None:
    """在指定仓库提交组合上运行已批准的联调命令。"""
    with _errors():
        result = asyncio.run(_controller().test_integration(requirement_id, ac_id))
        _show(result)
        if next(check.status for check in result.integration if check.ac_id == ac_id) != "passed":
            raise typer.Exit(1)


@app.command()
def evidence(requirement_id: str, manifest: Path) -> None:
    """录入外部联调环境中观察到的提交组合和结果。"""
    with _errors():
        result = IntegrationEvidence.model_validate(_read(manifest))
        _show(_controller().record_evidence(requirement_id, result))
