"""CLI commands for local external change approvals and requirement side effects."""

from __future__ import annotations

import asyncio
import json
from getpass import getuser
from pathlib import Path

import typer

from agentforge.config.loader import load_global_agent_config
from agentforge.control.controller import WorkflowController

app = typer.Typer(help="查看和审批单仓测试环境变更。")


def _show(data) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _secret_input(mappings: list[str], scope: str) -> dict[str, dict[str, str]]:
    """Read requested variables interactively without accepting secrets in argv."""
    entries: dict[str, dict[str, str]] = {}
    allowed = {
        name for provider in load_global_agent_config().mcps.values()
        for current_scope, binding in provider.credentials.items()
        if binding.allow_ephemeral_prompt and current_scope == scope
        for name in binding.env_vars
    }
    for mapping in mappings:
        resource, _, name = mapping.partition(":")
        if not resource or name not in allowed:
            raise typer.BadParameter("Use resource_id:ENV_VAR for an authorized temporary credential")
        entries.setdefault(resource, {})[name] = typer.prompt(name, hide_input=True)
    return entries


@app.command("diff")
def diff(run_id: str, repo: Path = typer.Option(Path("."))) -> None:
    _show(WorkflowController(repo).external_state(run_id))


def _decide(run_id: str, repo: Path, action: str, digest: str, feedback: str, credential: list[str]) -> None:
    try:
        result = asyncio.run(WorkflowController(repo).decide_external(
            run_id, action=action, actor=getuser(), digest=digest, feedback=feedback,
            credentials=_secret_input(credential, "test_apply") if credential else {},
        ))
    except (ValueError, RuntimeError, KeyError) as exc:
        raise typer.BadParameter(str(exc)) from None
    _show(result.model_dump(mode="json"))


@app.command("approve")
def approve(
    run_id: str, digest: str = typer.Option(..., "--digest"), repo: Path = typer.Option(Path(".")),
    credential: list[str] = typer.Option([], "--credential"),
) -> None:
    _decide(run_id, repo, "approve", digest, "", credential)


@app.command("reject")
def reject(
    run_id: str, digest: str = typer.Option(..., "--digest"), feedback: str = typer.Option(..., "-m"),
    repo: Path = typer.Option(Path(".")),
) -> None:
    _decide(run_id, repo, "reject", digest, feedback, [])


@app.command("retry")
def retry(run_id: str, repo: Path = typer.Option(Path(".")), credential: list[str] = typer.Option([], "--credential")) -> None:
    _decide(run_id, repo, "retry", "", "", credential)
