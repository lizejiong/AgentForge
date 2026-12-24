"""CLI entry points for requirement delivery."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from getpass import getuser
from pathlib import Path

import typer
import yaml
from pydantic import BaseModel

from agentforge.cli.external import _secret_input
from agentforge.cli.external import _show as _show_json
from agentforge.control.controller import WorkflowController
from agentforge.requirements._managed_repos import ManagedRepoRequest
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.models import (
    BusinessProject,
    DeliveryPlan,
    IntegrationEvidence,
    RequirementRequest,
)

app = typer.Typer(help="导入资料、规划跨仓需求、派发单仓运行与整体验收。")
repo_app = typer.Typer(help="接入、同步、查询和清理服务端托管 Git 仓库。")
app.add_typer(repo_app, name="repo")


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


@repo_app.command("clone")
def clone_managed_repository(project_id: str, repo_id: str, remote: str, branch: str = "main") -> None:
    """登记并克隆一个远端仓；重复相同参数会核对既有登记。"""
    with _errors():
        _show(_controller().clone_managed(project_id, ManagedRepoRequest(repo_id=repo_id, remote=remote, branch=branch), getuser()))


@repo_app.command("list")
def list_managed_repositories(project_id: str) -> None:
    """列出托管仓登记状态、最近同步与失败克隆清理身份。"""
    with _errors():
        _show_json([repo.model_dump(mode="json") for repo in _controller().managed_repositories(project_id)])


@repo_app.command("fetch")
def fetch_managed_repository(project_id: str, repo_id: str, branch: str | None = None) -> None:
    """只同步指定远端分支，不修改已有需求基线。"""
    with _errors():
        result = _controller().fetch_managed(project_id, repo_id, branch, getuser())
        _show_json({**result, "repository": result["repository"].model_dump(mode="json")})


@repo_app.command("branches")
def list_managed_branches(project_id: str, repo_id: str) -> None:
    """查询远端当前分支及提交 SHA。"""
    with _errors():
        _show_json(_controller().list_managed_branches(project_id, repo_id))


@repo_app.command("cleanup")
def cleanup_managed_repository(
    project_id: str, repo_id: str,
    identity: str = typer.Option(..., "--identity", help="repo list 中显示的失败克隆清理身份"),
    yes: bool = typer.Option(False, "--yes", help="确认删除指定失败克隆"),
) -> None:
    """仅删除可确认无主的失败克隆临时目录。"""
    with _errors():
        if not yes and not typer.confirm("确认清理这个失败克隆的临时目录？"):
            raise typer.Abort()
        _show(_controller().cleanup_managed(project_id, repo_id, identity, getuser()))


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
        asyncio.run(controller.flush_publications(requirement_id))


@app.command()
def run(requirement_id: str) -> None:
    """按依赖派发待执行的子 Run。"""
    with _errors():
        controller = _controller()
        asyncio.run(controller.advance(requirement_id))
        asyncio.run(controller.flush_publications(requirement_id))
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

@app.command("confirm-clarification")
def confirm_clarification(requirement_id: str, clarification_id: str, decision: str = typer.Option(..., "-m")) -> None:
    with _errors():
        _show(_controller().confirm_clarification(requirement_id, clarification_id, decision, getuser()))


@app.command("prod-status")
def prod_status(requirement_id: str) -> None:
    with _errors():
        _show_json(asyncio.run(_controller().production_status(requirement_id)))


@app.command("prod-plan")
def prod_plan(requirement_id: str, credential: list[str] = typer.Option([], "--credential")) -> None:
    with _errors():
        _show_json(asyncio.run(_controller().preview_production(
            requirement_id, _secret_input(credential, "prod_ticket") if credential else {},
        )))


@app.command("prod-submit")
def prod_submit(
    requirement_id: str, plan_id: str, digest: str = typer.Option(..., "--digest"),
    credential: list[str] = typer.Option([], "--credential"),
) -> None:
    async def submit():
        controller = _controller()
        result = await controller.submit_production(
            requirement_id, plan_id, digest, getuser(), _secret_input(credential, "prod_ticket") if credential else {},
        )
        await controller.flush_publications(requirement_id)
        return result

    with _errors():
        _show_json(asyncio.run(submit()))


@app.command("prod-disposition")
def prod_disposition(requirement_id: str, plan_id: str, disposition: str) -> None:
    with _errors():
        _controller().dispose_production_ticket(requirement_id, plan_id, disposition, getuser())


@app.command("publish-status")
def publish_status(requirement_id: str) -> None:
    with _errors():
        _show_json(_controller().publication_rows(requirement_id))


@app.command("publish-retry")
def publish_retry(requirement_id: str, pub_id: str | None = typer.Option(None)) -> None:
    with _errors():
        _show_json(asyncio.run(_controller().retry_publication(requirement_id, pub_id)))
