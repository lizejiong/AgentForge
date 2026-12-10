"""Rich 终端视图：doctor / status / logs / trace / cost。"""

from __future__ import annotations

import time
from pathlib import Path

import yaml
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from agentforge.contracts.impl import ChangeBundleArtifact, TaskDAGArtifact
from agentforge.contracts.verify import AcceptanceReportArtifact
from agentforge.control.models import DoctorSnapshot, RunSnapshot
from agentforge.kernel.store import EventLog

console = Console()


def render_doctor(snap: DoctorSnapshot) -> None:
    console.print(
        Panel(
            f"[bold]项目:[/bold] {snap.project_name} ({snap.project_id})\n"
            f"[bold]Git 状态:[/bold] {'[green]正常[/green]' if snap.git_ok else '[red]异常[/red]'} "
            f"({snap.orig_branch or '-'} @ {(snap.head_sha or '')[:8]}) — {snap.git_detail}",
            title="AgentForge 环境预检（Doctor）",
        )
    )
    table = Table(title="外部 Coding Agent 能力矩阵")
    table.add_column("适配器")
    table.add_column("版本")
    table.add_column("已安装")
    table.add_column("认证状态")
    table.add_column("只读限权")
    table.add_column("结构化输出")
    table.add_column("会话续聊")
    table.add_column("实时进度")
    table.add_column("用量统计")
    table.add_column("选模型")
    table.add_column("MCP隔离")

    def _yn(val: bool) -> str:
        return "[green]支持[/green]" if val else "[red]不支持[/red]"

    for a in snap.adapters:
        table.add_row(
            a.cli_name,
            a.cli_version,
            "[green]是[/green]" if a.installed else "[red]否[/red]",
            f"{'[green]已登录[/green]' if a.authenticated else '[red]未登录[/red]'} ({a.auth_detail[:28]})",
            a.sandbox_error or _yn(a.read_only_enforced),
            _yn(a.structured_output),
            _yn(a.session_resume),
            _yn(a.stream_progress),
            _yn(a.cost_telemetry),
            _yn(a.model_selection),
            _yn(a.mcp_scoping),
        )
    console.print(table)

    if snap.roles:
        rtbl = Table(title="岗位路由与预检（7 Roles）")
        rtbl.add_column("岗位")
        rtbl.add_column("CLI")
        rtbl.add_column("模型")
        rtbl.add_column("推理")
        rtbl.add_column("技能包")
        rtbl.add_column("MCP")
        rtbl.add_column("来源")
        rtbl.add_column("状态")
        for r in snap.roles:
            if r.ready:
                status_txt = "[green]就绪[/green]"
                if r.warnings:
                    status_txt += f" [yellow]({r.warnings[0]})[/yellow]"
            else:
                status_txt = f"[red]异常[/red] ({'; '.join(r.errors[:2])})"
            rtbl.add_row(
                r.role_name,
                r.cli,
                r.model or "(默认)",
                r.reasoning_effort or "-",
                ", ".join(r.skills) or "-",
                ", ".join(r.mcps) or "-",
                r.source,
                status_txt,
            )
        console.print(rtbl)


def render_run_status(snap: RunSnapshot) -> None:
    lock_line = "未加锁"
    if snap.lock.locked:
        stuck = " [yellow](原执行器可能卡住，拒绝强行接管)[/yellow]" if snap.lock.possibly_stuck else ""
        lock_line = f"由 PID {snap.lock.owner_pid} 持有文件锁{stuck}"

    report_line = "-"
    if snap.report_valid is not None:
        report_line = "[green]有效[/green]" if snap.report_valid else f"[red]已过期 ({snap.report_validity_detail})[/red]"

    body = (
        f"[bold]运行实例:[/bold] {snap.run_slug} ({snap.run_id})\n"
        f"[bold]模式:[/bold] {snap.entry_mode} / HITL={snap.hitl_mode} | [bold]状态:[/bold] [cyan]{snap.status}[/cyan]\n"
        f"[bold]阶段/步骤:[/bold] {snap.current_stage} / {snap.current_step}（周期={snap.current_cycle}，跨阶段回退={snap.cross_stage_rollbacks}）\n"
        f"[bold]集成分支:[/bold] {snap.integration_branch}（基线={snap.base_commit_sha[:8]}，送验={(snap.submitted_commit_sha or '-')[:8]}，终验={(snap.verified_commit_sha or '-')[:8]}）\n"
        f"[bold]执行锁:[/bold] {lock_line} | [bold]报告状态:[/bold] {report_line}"
    )
    if snap.pause_context.get("message"):
        body += f"\n[bold yellow]提示信息:[/bold yellow] {snap.pause_context['message']}"
    console.print(Panel(body, title="WorkflowRun 状态总览"))

    if evaluation := snap.evaluation:
        console.print(f"运行复盘 {evaluation.score}/100 · 重试 {evaluation.retries} 次 · "
                      f"调用耗时 {evaluation.duration_ms / 1000:.1f} 秒 · "
                      f"Token {evaluation.tokens if evaluation.tokens is not None else '未上报'} · "
                      f"关键产物 {len(evaluation.present_artifacts)}/{len(evaluation.expected_artifacts)}")
        if evaluation.stopped_at:
            console.print(f"停止位置：{evaluation.stopped_at}", markup=False)
        if evaluation.stop_reason:
            console.print(evaluation.stop_reason, markup=False)
        for item in evaluation.bottlenecks:
            console.print(f"{item.step} · {item.role} · {item.retries} 次重试 · {item.failures} 次失败 · "
                          f"{item.duration_ms / 1000:.1f} 秒 · {item.tokens} 已记录 Token", markup=False)
        for suggestion in evaluation.suggestions:
            console.print(f"{suggestion.target} · {suggestion.step} · {suggestion.addition}", markup=False)

    if snap.steps:
        st_table = Table(title="步骤与门禁状态")
        st_table.add_column("周期")
        st_table.add_column("阶段")
        st_table.add_column("步骤")
        st_table.add_column("状态")
        st_table.add_column("尝试次数")
        st_table.add_column("提交 SHA")
        for s in snap.steps:
            st_table.add_row(
                str(s.cycle),
                s.stage,
                s.step_key,
                s.status,
                str(s.attempt),
                (s.commit_sha or "-")[:8],
            )
        console.print(st_table)


def render_runs_table(runs: list[RunSnapshot]) -> None:
    table = Table(title="AgentForge 运行列表")
    table.add_column("Run ID")
    table.add_column("Run Slug")
    table.add_column("模式")
    table.add_column("状态")
    table.add_column("阶段/步骤")
    table.add_column("集成分支")
    for r in runs:
        table.add_row(
            r.run_id,
            r.run_slug,
            f"{r.entry_mode}/{r.hitl_mode}",
            r.status,
            f"{r.current_stage}/{r.current_step}",
            r.integration_branch,
        )
    console.print(table)


def render_cost(snap: RunSnapshot) -> None:
    c = snap.cost
    console.print(
        Panel(
            f"[bold]外部 Agent 调用次数:[/bold] {c.invocation_count}\n"
            f"[bold]累计耗时:[/bold] {c.total_duration_ms} ms\n"
            f"[bold]输入 Token:[/bold] {c.total_input_tokens}\n"
            f"[bold]输出 Token:[/bold] {c.total_output_tokens}\n"
            f"[bold]累计费用 (USD):[/bold] ${c.total_cost_usd:.4f}",
            title=f"调用耗时与费用统计 — {snap.run_slug}",
        )
    )
    if c.by_role:
        rtbl = Table(title="按岗位成本与耗时分布")
        rtbl.add_column("岗位")
        rtbl.add_column("调用次数")
        rtbl.add_column("累计耗时(ms)")
        rtbl.add_column("输入 Token")
        rtbl.add_column("输出 Token")
        rtbl.add_column("费用($)")
        for role_name, b in c.by_role.items():
            rtbl.add_row(
                role_name,
                str(b.invocation_count),
                str(b.duration_ms),
                str(b.input_tokens),
                str(b.output_tokens),
                f"{b.cost_usd:.4f}",
            )
        console.print(rtbl)

    if snap.invocations:
        tbl = Table(title="调用记录（InvocationRecord — 与门禁验收结果分离展示）")
        tbl.add_column("调用 ID")
        tbl.add_column("步骤")
        tbl.add_column("岗位")
        tbl.add_column("CLI / 模型")
        tbl.add_column("触发原因")
        tbl.add_column("模式")
        tbl.add_column("进程退出原因")
        tbl.add_column("耗时(ms)")
        tbl.add_column("费用($)")
        for inv in snap.invocations:
            cost_s = f"{inv['cost_usd']:.4f}" if inv.get("cost_usd") is not None else "-"
            cli_model = f"{inv['cli_name']}/{inv['model']}" if inv.get("model") else inv["cli_name"]
            tbl.add_row(
                inv["invocation_id"],
                inv["step_key"],
                str(inv.get("role_name") or "-"),
                cli_model,
                str(inv.get("trigger_reason") or "initial"),
                inv["mode"],
                inv["exit_reason"],
                str(inv["duration_ms"]),
                cost_s,
            )
        console.print(tbl)


def render_trace(integration_dir: Path, run_slug: str) -> None:
    run_dir = integration_dir / ".agentforge" / "runs" / run_slug
    acc_file = run_dir / "verify" / "acceptance-report.yaml"
    tasks_file = run_dir / "impl" / "tasks.yaml"
    cb_file = run_dir / "impl" / "change-bundle.yaml"

    task_map: dict[str, list[str]] = {}
    if tasks_file.is_file():
        dag = TaskDAGArtifact.model_validate(yaml.safe_load(tasks_file.read_text(encoding="utf-8")))
        for t in dag.tasks:
            for ac in t.ac_refs:
                task_map.setdefault(ac, []).append(t.id)

    commit_map: dict[str, str] = {}
    if cb_file.is_file():
        cb = ChangeBundleArtifact.model_validate(yaml.safe_load(cb_file.read_text(encoding="utf-8")))
        for t in cb.tasks:
            commit_map[t.task_id] = (t.commit_sha or "-")[:8]

    if acc_file.is_file():
        acc = AcceptanceReportArtifact.model_validate(yaml.safe_load(acc_file.read_text(encoding="utf-8")))
        console.print(
            Panel(
                f"[bold]本次检查:[/bold] {acc.check_scope_line}\n"
                f"[bold]本次结果:[/bold] {acc.result_line}\n"
                f"[bold]送验提交:[/bold] {acc.submitted_commit_sha[:8]} -> [bold]最终受验提交:[/bold] {acc.verified_commit_sha[:8]}",
                title=f"全链路追溯 — {run_slug}",
            )
        )
        if acc.verdicts:
            tbl = Table(title="验收标准（AC）追溯矩阵")
            tbl.add_column("AC 编号")
            tbl.add_column("必选")
            tbl.add_column("审计结论")
            tbl.add_column("关联任务与提交")
            tbl.add_column("最小测试证据")
            for v in acc.verdicts:
                tids = task_map.get(v.ac_id, [])
                tc = ", ".join(f"{tid}({commit_map.get(tid, '-')})" for tid in tids) or "-"
                ev = ", ".join(v.evidence_case_ids) or "-"
                tbl.add_row(v.ac_id, "是" if v.required else "否", v.status, tc, ev)
            console.print(tbl)
        return

    console.print("[yellow]当前运行实例尚未生成 acceptance-report.yaml。[/yellow]")


def render_logs(events_path: Path, run_id: str, follow: bool = False) -> None:
    log = EventLog(events_path, run_id=run_id)
    cursor = 0
    while True:
        entries = log.read_since(after_seq=cursor)
        for e in entries:
            cursor = e.seq
            step = f" [{e.step_key}]" if e.step_key else ""
            console.print(f"[dim]#{e.seq} {e.ts}[/dim] [cyan]{e.event_type}[/cyan]{step} {e.payload}")
        if not follow:
            break
        try:
            time.sleep(0.3)
        except KeyboardInterrupt:
            break
