"""CLI subcommands for AgentForge E2E (`af e2e init`, `af e2e install-local`)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional

import typer

from agentforge.cli.views import console
from agentforge.e2e.installation import setup_runner
from agentforge.e2e.scaffold import (
    install_local_e2e_core,
    scaffold_e2e_repo,
)

app = typer.Typer(name="e2e", help="管理业务仓 E2E 脚手架与 AgentForge Runner 安装。")


@app.command("init")
def e2e_init(
    repo: Optional[Path] = typer.Option(None, help="目标业务 Web 仓库路径（默认当前目录）"),
    core_spec: Optional[str] = typer.Option(
        None,
        "--core-spec",
        help="可选，直接开发 Runner 时写入 package.json 的版本范围",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="仅预览将创建或修改的文件，不落盘"),
    force: bool = typer.Option(False, "--force", help="覆盖已存在的模板文件（不覆盖 package.json 已有脚本）"),
) -> None:
    """在业务 Web 仓初始化标准 e2e/ 骨架、脚本与安全忽略规则。"""
    root = (repo or Path.cwd()).resolve()
    try:
        res = scaffold_e2e_repo(root, core_spec=core_spec, dry_run=dry_run, force=force)
    except ValueError as exc:
        console.print(f"[red]初始化失败：[/red] {exc}")
        raise typer.Exit(code=1) from exc

    mode_label = "[DRY-RUN] " if res.dry_run else ""
    console.print(f"[bold]{mode_label}E2E 脚手架完成[/bold]（包管理器：{res.package_manager}）")
    for act in res.actions:
        color = {"create": "green", "update": "cyan", "skip": "dim"}[act.action]
        suffix = f" ({act.reason})" if act.reason else ""
        console.print(f"  [{color}]{act.action.upper():6s}[/{color}] {act.path}{suffix}")
    for warn in res.warnings:
        console.print(f"[yellow]警告：[/yellow] {warn}")
    if res.next_steps:
        console.print("\n[bold]后续步骤：[/bold]")
        for step in res.next_steps:
            console.print(f"  - {step}")


@app.command("install-local")
def e2e_install_local(
    repo: Optional[Path] = typer.Option(None, help="目标业务 Web 仓库路径（默认当前目录）"),
    core_dir: Optional[Path] = typer.Option(
        None,
        "--core-dir",
        help="本地 AgentForge/packages/e2e-core 目录路径（默认自动定位）",
    ),
) -> None:
    """Phase 1 可重复本地依赖安装：打包并安装 @company/e2e-core 到 node_modules（不修改 package.json）。"""
    root = (repo or Path.cwd()).resolve()
    try:
        res = install_local_e2e_core(root, core_dir=core_dir)
    except (ValueError, RuntimeError) as exc:
        console.print(f"[red]本地安装失败：[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(f"[bold green]本地安装完成[/bold green]（{res.tarball_name}）")
    console.print(f"  CLI 入口：{res.bin_path}")
    console.print(f"  下一步：{res.package_manager} run e2e:spec")


@app.command("setup")
def e2e_setup(api_only: bool = typer.Option(False, "--api-only")) -> None:
    """安装 AgentForge 自带的 Runner，默认同时安装 Chromium 和 FFmpeg。"""
    try:
        root = setup_runner(with_browser=not api_only)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        console.print(f"[red]Runner 安装失败[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(f"Runner 已就绪 {root}")
