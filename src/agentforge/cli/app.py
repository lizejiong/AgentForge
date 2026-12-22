"""AgentForge CLI entrypoint (`agentforge` / `af`) strictly delegating to WorkflowController."""

from __future__ import annotations

import asyncio
import sys
import webbrowser
from contextlib import redirect_stdout
from pathlib import Path
from typing import Optional

import typer
import uvicorn
import yaml

from agentforge.adapters.mcp_doctor import mcp_matrix
from agentforge.cli.e2e import app as e2e_app
from agentforge.cli.external import app as external_app
from agentforge.cli.interactive import prompt_clarification_questions, prompt_hitl_decision
from agentforge.cli.requirements import app as requirement_app
from agentforge.cli.views import (
    console,
    render_cost,
    render_doctor,
    render_logs,
    render_run_status,
    render_runs_table,
    render_trace,
)
from agentforge.config.detector import detect_project_config
from agentforge.config.loader import ensure_gitignore, save_config
from agentforge.config.schema import AgentForgeConfig
from agentforge.contracts.spec import QuestionsArtifact
from agentforge.control.controller import WorkflowController
from agentforge.control.doctor import diagnose_project_commands
from agentforge.kernel.lock import RunLockBusyError
from agentforge.server.app import create_app

app = typer.Typer(name="agentforge", help="AgentForge：协议驱动的 AI 原生软件工程平台（外部 Coding Agent + 确定性工程内核）。")
app.add_typer(requirement_app, name="requirement")
app.add_typer(external_app, name="external")
app.add_typer(e2e_app, name="e2e")


def _controller(repo: Path | None = None) -> WorkflowController:
    return WorkflowController(repo_root=(repo or Path.cwd()).resolve(), surface="cli")


def _resolve_run_id(ctrl: WorkflowController, run_ref: str | None) -> str:
    if run_ref:
        by_id = ctrl.store.get_run(run_ref)
        if by_id:
            return by_id.run_id
        by_slug = ctrl.store.get_run_by_slug(run_ref)
        if by_slug:
            return by_slug.run_id
        raise typer.BadParameter(f"未找到运行实例：{run_ref}")
    runs = ctrl.store.list_runs(project_id=ctrl.default_project.project_id)
    if not runs:
        raise typer.BadParameter("当前工作区暂无任何运行记录。")
    return runs[0].run_id


async def _drive_interactive_loop(ctrl: WorkflowController, run_id: str, interactive: bool) -> None:
    while True:
        snap = ctrl.get_status(run_id)
        render_run_status(snap)
        if snap.status != "PAUSED_HITL" or not interactive:
            return

        kind = snap.pause_context.get("kind", "")
        if kind == "clarify":
            art = ctrl.get_artifact(run_id, "spec/questions.yaml")
            q_art = QuestionsArtifact.model_validate(yaml.safe_load(art.content))
            sub = prompt_clarification_questions(q_art)
            ctrl.submit_clarify(run_id, sub)
            await ctrl.execute_run(run_id, proceed_from_hitl=True)
            continue

        action, feedback = prompt_hitl_decision(snap.current_step, snap.pause_context.get("draft_paths", []))
        if action == "approve":
            res = await ctrl.approve(run_id, background=False)
            if not res.ok:
                console.print(f"[red]审批被门禁拦截：[/red] {res.message}")
                for e in res.validation_errors:
                    console.print(f"  - {e}")
        elif action == "reject":
            await ctrl.reject(run_id, feedback, background=False)
        else:
            console.print(f"[dim]已暂停。可直接编辑草稿，完成后执行 `af approve {run_id}` 继续。[/dim]")
            return


@app.command()
def init(repo: Optional[Path] = typer.Option(None, help="目标 Git 仓库路径")) -> None:
    """初始化 .agentforge/config.yaml（自动探测构建/测试命令）并更新 .gitignore。"""
    root = (repo or Path.cwd()).resolve()
    detected = detect_project_config(root)
    cfg = AgentForgeConfig(project=detected)
    cfg_path = save_config(root, cfg)
    gi_updated = ensure_gitignore(root)
    console.print(f"[green]已生成配置文件：[/green] {cfg_path}")
    _, unsupported = diagnose_project_commands(root, detected)
    for field, detail in unsupported.items():
        console.print(f"{field} 无法直接执行  |  {detail}", style="yellow", markup=False)
    if gi_updated:
        console.print("[green]已更新 .gitignore[/green]（加入 .agentforge/state/ 与 .agentforge/worktrees/）")


@app.command()
def doctor(
    repo: Optional[Path] = typer.Option(None, help="目标 Git 仓库路径"),
    json_output: bool = typer.Option(False, "--json", help="输出 JSON 诊断结果"),
    check_mcp: bool = typer.Option(False, "--mcp-matrix", help="运行离线 MCP 隔离探针"),
    codex_binary: Path | None = typer.Option(None, "--codex-binary", help="MCP 探针使用的 Codex 原生入口"),
) -> None:
    """检查 Git 仓库、运行环境及 Agent 适配器。"""
    if check_mcp:
        from agentforge.cli.external import _show

        _show(asyncio.run(mcp_matrix(codex_binary)))
        return
    if json_output:
        with redirect_stdout(sys.stderr):
            snap = asyncio.run(_controller(repo).doctor())
        typer.echo(snap.model_dump_json())
    else:
        render_doctor(asyncio.run(_controller(repo).doctor()))


@app.command()
def review(run_id: Optional[str] = typer.Argument(None), repo: Optional[Path] = typer.Option(None)) -> None:
    """查看当前待审批门禁的草稿内容与状态。"""
    ctrl = _controller(repo)
    rid = _resolve_run_id(ctrl, run_id)
    snap = ctrl.get_status(rid)
    render_run_status(snap)
    for rel in snap.pause_context.get("draft_paths", []):
        try:
            art = ctrl.get_artifact(rid, rel)
            console.rule(art.rel_path)
            console.print(art.content[:4000])
        except Exception as exc:
            console.print(f"[red]读取 {rel} 失败：{exc}[/red]")


@app.command()
def approve(run_id: Optional[str] = typer.Argument(None), repo: Optional[Path] = typer.Option(None)) -> None:
    """批准当前人工审批门禁（离开前将重新执行完整校验）。"""
    ctrl = _controller(repo)
    rid = _resolve_run_id(ctrl, run_id)
    try:
        res = asyncio.run(ctrl.approve(rid, background=False))
    except RunLockBusyError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    if not res.ok:
        console.print(f"[red]{res.message}[/red]")
        for e in res.validation_errors:
            console.print(f"  - {e}")
        raise typer.Exit(code=1)
    render_run_status(ctrl.get_status(rid))


@app.command()
def reject(
    feedback: str = typer.Option(..., "--feedback", "-m", help="打回修改意见"),
    run_id: Optional[str] = typer.Argument(None),
    repo: Optional[Path] = typer.Option(None),
) -> None:
    """附批注打回当前门禁并触发 Agent 修订。"""
    ctrl = _controller(repo)
    rid = _resolve_run_id(ctrl, run_id)
    try:
        asyncio.run(ctrl.reject(rid, feedback=feedback, background=False))
    except RunLockBusyError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    render_run_status(ctrl.get_status(rid))


@app.command()
def cancel(run_id: Optional[str] = typer.Argument(None), repo: Optional[Path] = typer.Option(None)) -> None:
    """发起跨进程协作取消（写入取消标志，不强抢活跃执行器文件锁）。"""
    ctrl = _controller(repo)
    rid = _resolve_run_id(ctrl, run_id)
    res = asyncio.run(ctrl.request_cancel(rid))
    console.print(f"[cyan]{res.status}[/cyan]: {res.message}")


@app.command()
def resume(
    run_id: Optional[str] = typer.Argument(None),
    non_interactive: bool = typer.Option(False, "--non-interactive"),
    repo: Optional[Path] = typer.Option(None),
) -> None:
    """断点幂等恢复中断或升级暂停的运行实例（自动对账并保护草稿/人工修改）。"""
    ctrl = _controller(repo)
    rid = _resolve_run_id(ctrl, run_id)

    async def _go() -> None:
        try:
            await ctrl.resume(rid, background=False)
        except RunLockBusyError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
        await _drive_interactive_loop(ctrl, rid, interactive=not non_interactive)

    asyncio.run(_go())


@app.command()
def status(run_id: Optional[str] = typer.Argument(None), repo: Optional[Path] = typer.Option(None)) -> None:
    """查看指定 Run 状态，或列出当前工作区全部 Run。"""
    ctrl = _controller(repo)
    if run_id:
        rid = _resolve_run_id(ctrl, run_id)
        render_run_status(ctrl.get_status(rid))
    else:
        render_runs_table(ctrl.list_runs(project_id=ctrl.default_project.project_id))


@app.command()
def logs(
    run_id: Optional[str] = typer.Argument(None),
    follow: bool = typer.Option(False, "-f", "--follow", help="持续跟踪脱敏事件日志"),
    repo: Optional[Path] = typer.Option(None),
) -> None:
    """查看或实时跟踪脱敏事件总线（events.jsonl）。"""
    ctrl = _controller(repo)
    rid = _resolve_run_id(ctrl, run_id)
    run_rec = ctrl.store.get_run(rid)
    assert run_rec is not None
    engine = ctrl._engine_for_run(run_rec)
    render_logs(engine.event_log_path(run_rec.run_slug), run_id=rid, follow=follow)


@app.command()
def trace(run_id: Optional[str] = typer.Argument(None), repo: Optional[Path] = typer.Option(None)) -> None:
    """展示 AC → 任务 → 提交 → 最小测试证据的全链路追溯矩阵。"""
    ctrl = _controller(repo)
    rid = _resolve_run_id(ctrl, run_id)
    run_rec = ctrl.store.get_run(rid)
    assert run_rec is not None
    engine = ctrl._engine_for_run(run_rec)
    render_trace(engine.git.integration_dir(run_rec.run_slug), run_rec.run_slug)


@app.command()
def cost(run_id: Optional[str] = typer.Argument(None), repo: Optional[Path] = typer.Option(None)) -> None:
    """查看调用明细、耗时、Token 与费用统计。"""
    ctrl = _controller(repo)
    rid = _resolve_run_id(ctrl, run_id)
    render_cost(ctrl.get_status(rid))


@app.command()
def clean(run_id: Optional[str] = typer.Argument(None), repo: Optional[Path] = typer.Option(None)) -> None:
    """复检并清理无进程占用的残留 Worktree，并将清理完成的 CANCEL_PENDING_CLEANUP 转为 CANCELED。"""
    ctrl = _controller(repo)
    rid = _resolve_run_id(ctrl, run_id) if run_id else None
    cleaned = asyncio.run(ctrl.clean_worktrees(run_id=rid))
    if not cleaned:
        console.print("[dim]暂无可安全清理的残留 Worktree。[/dim]")
    else:
        for item in cleaned:
            console.print(f"[green]已清理：[/green] {item}")


@app.command()
def ui(
    host: str = typer.Option("127.0.0.1", "--host", help="监听地址（默认 127.0.0.1；单机远程可设为 0.0.0.0）"),
    port: int = typer.Option(8765, "--port", help="监听端口"),
    public_url: Optional[str] = typer.Option(None, "--public-url", help="对外访问 URL（加入 Origin 白名单）"),
    no_open: bool = typer.Option(False, "--no-open", help="启动后不自动打开浏览器"),
    repo: Optional[Path] = typer.Option(None),
) -> None:
    """启动 Web 控制台（默认 127.0.0.1 本地模式，可通过环境变量切换单机服务模式）。"""
    from agentforge.requirements.store import RequirementStore
    from agentforge.server.runtime import load_runtime_config

    req_store = RequirementStore()
    runtime = load_runtime_config(port=port, host=host, public_url=public_url, hub_root=req_store.root)
    ctrl = WorkflowController(repo_root=(repo or Path.cwd()).resolve(), surface="web")
    fastapi_app = create_app(ctrl, port=port, requirement_store=req_store, runtime=runtime)
    display_host = "127.0.0.1" if host == "0.0.0.0" else host
    url = runtime.public_url or f"http://{display_host}:{port}"
    mode_desc = f"模式：{runtime.deploy_mode}，认证：{runtime.auth_mode}"
    console.print(f"[bold green]AgentForge 控制台已启动[/bold green]：{url}（{mode_desc}）")
    if not no_open and host == "127.0.0.1":
        try:
            webbrowser.open(url)
        except Exception:
            pass
    uvicorn.run(
        fastapi_app,
        host=host,
        port=port,
        log_level="info",
        proxy_headers=runtime.trust_proxy,
        forwarded_allow_ips="*" if runtime.trust_proxy else None,
    )


def main() -> None:
    app()


if __name__ == "__main__":
    main()
