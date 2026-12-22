"""Unit and live-bwrap tests for SandboxBackend and command environment sanitization."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

from agentforge.kernel.command_runner import run_command
from agentforge.kernel.sandbox import (
    BwrapSandbox,
    NoopSandbox,
    SandboxSpec,
    SandboxUnavailableError,
    build_agent_sandbox_spec,
    build_command_sandbox_spec,
    build_sanitized_command_env,
    clear_sandbox_cache,
    diagnose_sandbox,
    resolve_sandbox_backend,
)


def test_sanitized_command_env_strips_secrets_and_preserves_safe_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/agentforge",
        "LANG": "C.UTF-8",
        "HTTPS_PROXY": "http://proxy.internal:8080",
        "VIRTUAL_ENV": "/opt/venv",
        "ANTHROPIC_API_KEY": "sk-ant-secret-123",
        "OPENAI_API_KEY": "sk-openai-secret-456",
        "CODEX_API_KEY": "sk-codex-secret-789",
        "GEMINI_API_KEY": "gm-secret-000",
        "GH_TOKEN": "ghp_supersecret",
        "AGENTFORGE_USERS": "admin:topsecret",
        "AGENTFORGE_SESSION_SECRET": "session-secret",
        "CUSTOM_PRIVATE_TOKEN": "should-not-leak",
        "UNRELATED_HOST_VAR": "ignore-me",
    }
    monkeypatch.setenv("AGENTFORGE_ORG_CONFIG", "/nonexistent-org-config.yaml")
    sanitized = build_sanitized_command_env(fake_env, env_extra={"CUSTOM_TEST_FLAG": "1"})

    assert sanitized["PATH"] == "/usr/bin:/bin"
    assert sanitized["HOME"] == "/home/agentforge"
    assert sanitized["HTTPS_PROXY"] == "http://proxy.internal:8080"
    assert sanitized["VIRTUAL_ENV"] == "/opt/venv"
    assert sanitized["CUSTOM_TEST_FLAG"] == "1"

    for secret_key in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "GEMINI_API_KEY",
        "GH_TOKEN",
        "AGENTFORGE_USERS",
        "AGENTFORGE_SESSION_SECRET",
        "CUSTOM_PRIVATE_TOKEN",
        "UNRELATED_HOST_VAR",
    ):
        assert secret_key not in sanitized


def test_bwrap_wrap_command_builds_expected_mounts_and_flags(tmp_path: Path) -> None:
    ws = tmp_path / "worktree"
    ws.mkdir()
    hub = tmp_path / "hub"
    hub.mkdir()
    ro_snap = hub / "snapshots" / "s1"
    ro_snap.mkdir(parents=True)
    rw_tmp = tmp_path / "report_tmp"
    rw_tmp.mkdir()
    cred_file = tmp_path / "git-credentials"
    cred_file.write_text("https://user:pass@example.com\n", encoding="utf-8")

    spec = SandboxSpec(
        workspace=ws,
        workspace_writable=True,
        writable_paths=(rw_tmp,),
        readonly_paths=(ro_snap,),
        hidden_paths=(hub, cred_file),
        network_mode="none",
        isolate_pid=True,
    )
    sandbox = BwrapSandbox(binary="/usr/bin/bwrap")
    wrapped = sandbox.wrap_command(["/usr/bin/python3", "-m", "pytest"], spec)

    assert wrapped[0] == "/usr/bin/bwrap"
    assert "--unshare-pid" in wrapped
    assert "--unshare-net" in wrapped
    assert "--die-with-parent" in wrapped
    # Hidden directory masked BEFORE selective read-only snapshot re-mount
    hub_idx = wrapped.index(str(hub))
    snap_idx = wrapped.index(str(ro_snap))
    assert hub_idx < snap_idx
    assert "--ro-bind" in wrapped and "/dev/null" in wrapped
    assert wrapped[-4:] == ["--", "/usr/bin/python3", "-m", "pytest"]


def test_agent_sandbox_spec_enforces_readonly_and_isolates_other_clis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    for rel in (".claude", ".codex", ".gemini", ".ssh", ".config/gh"):
        (fake_home / rel).mkdir(parents=True)
    hub = tmp_path / "hub"
    hub.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()
    inv_tmp = tmp_path / "inv_tmp"
    inv_tmp.mkdir()

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("AGENTFORGE_HUB", str(hub))

    spec = build_agent_sandbox_spec("claude-code", ws, read_only=True, tmp_dir=inv_tmp)
    assert spec.workspace_writable is False
    assert spec.network_mode == "host"
    assert spec.isolate_pid is True
    assert (fake_home / ".codex").resolve() in spec.hidden_paths
    assert (fake_home / ".gemini").resolve() in spec.hidden_paths
    assert (fake_home / ".ssh").resolve() in spec.hidden_paths
    assert hub.resolve() in spec.hidden_paths
    assert (fake_home / ".claude").resolve() not in spec.hidden_paths
    assert (fake_home / ".claude").resolve() in spec.writable_paths
    assert inv_tmp.resolve() in spec.writable_paths


def test_sandbox_fail_closed_and_auto_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_sandbox_cache()
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    monkeypatch.delenv("AGENTFORGE_SANDBOX_BACKEND", raising=False)
    monkeypatch.setenv("AGENTFORGE_DEPLOY_MODE", "local")
    assert isinstance(resolve_sandbox_backend(), NoopSandbox)

    monkeypatch.setenv("AGENTFORGE_DEPLOY_MODE", "server")
    with pytest.raises(SandboxUnavailableError):
        resolve_sandbox_backend()

    monkeypatch.setenv("AGENTFORGE_SANDBOX_BACKEND", "bwrap")
    with pytest.raises(SandboxUnavailableError):
        resolve_sandbox_backend()
    diag = diagnose_sandbox()
    assert diag["ready"] is False

    monkeypatch.setenv("AGENTFORGE_SANDBOX_BACKEND", "auto")
    backend = resolve_sandbox_backend()
    assert isinstance(backend, NoopSandbox)
    assert diagnose_sandbox()["ready"] is True

    monkeypatch.setenv("AGENTFORGE_SANDBOX_BACKEND", "off")
    assert isinstance(resolve_sandbox_backend(), NoopSandbox)
    clear_sandbox_cache()


@pytest.mark.asyncio
async def test_live_bwrap_masks_hub_strips_secrets_isolates_pid_and_blocks_outside_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_sandbox_cache()
    ok, reason = BwrapSandbox().probe()
    if not ok:
        pytest.skip(f"bwrap unavailable in test environment: {reason}")

    hub = tmp_path / "hub"
    hub.mkdir()
    secret_db = hub / "requirements.db"
    secret_db.write_text("TOP_SECRET_HUB_DATA", encoding="utf-8")

    outside = tmp_path / "outside"
    outside.mkdir()
    ws = tmp_path / "workspace"
    ws.mkdir()
    report_dir = tmp_path / "report_out"
    report_dir.mkdir()

    monkeypatch.setenv("AGENTFORGE_HUB", str(hub))
    monkeypatch.setenv("AGENTFORGE_SANDBOX_BACKEND", "bwrap")
    monkeypatch.setenv("AGENTFORGE_SANDBOX_TEST_NET", "none")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-never-visible")
    monkeypatch.setenv("GH_TOKEN", "ghp_never_visible")

    parent_pid = os.getpid()
    probe_script = (
        "import os, pathlib, sys\n"
        f"hub_file = pathlib.Path({str(secret_db)!r})\n"
        f"outside_file = pathlib.Path({str(outside / 'pwn.txt')!r})\n"
        f"ws_file = pathlib.Path({str(ws / 'ok.txt')!r})\n"
        f"rep_file = pathlib.Path({str(report_dir / 'junit.xml')!r})\n"
        "assert not hub_file.exists(), 'hub secret should be masked'\n"
        "assert 'ANTHROPIC_API_KEY' not in os.environ\n"
        "assert 'GH_TOKEN' not in os.environ\n"
        "npm_cache = pathlib.Path(os.environ['NPM_CONFIG_CACHE'])\n"
        "npm_cache.mkdir(parents=True, exist_ok=True)\n"
        "(npm_cache / 'probe').write_text('ok')\n"
        f"assert not pathlib.Path('/proc/{parent_pid}').exists() or os.getpid() <= 5\n"
        "try:\n"
        "    outside_file.write_text('bad')\n"
        "    raise AssertionError('write outside workspace should fail')\n"
        "except OSError:\n"
        "    pass\n"
        "ws_file.write_text('good')\n"
        "rep_file.write_text('<testsuite/>')\n"
        "print('SANDBOX_VERIFIED')\n"
    )

    res = await run_command(
        [sys.executable, "-c", probe_script],
        cwd=ws,
        timeout_sec=15,
        sandbox_writable_paths=(report_dir,),
    )
    assert res.exit_code == 0, f"stderr={res.stderr} stdout={res.stdout}"
    assert "SANDBOX_VERIFIED" in res.stdout
    assert (ws / "ok.txt").read_text(encoding="utf-8") == "good"
    assert (report_dir / "junit.xml").read_text(encoding="utf-8") == "<testsuite/>"
    assert not (outside / "pwn.txt").exists()


def test_command_sandbox_spec_respects_network_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFORGE_SANDBOX_TEST_NET", raising=False)
    assert build_command_sandbox_spec(tmp_path).network_mode == "none"

    monkeypatch.setenv("AGENTFORGE_SANDBOX_TEST_NET", "host")
    assert build_command_sandbox_spec(tmp_path).network_mode == "host"


def test_bwrap_nested_container_proc_fallback_and_apparmor_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from types import SimpleNamespace

    clear_sandbox_cache()
    ws = tmp_path / "ws"
    ws.mkdir()

    calls: list[list[str]] = []

    def _fake_run_nested(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(cmd)
        if "--proc" in cmd:
            return SimpleNamespace(
                returncode=1, stdout="", stderr="bwrap: Can't mount proc on /proc: Operation not permitted"
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run_nested)
    ok, mount_proc, detail = BwrapSandbox(binary="/usr/bin/bwrap").probe_capabilities()
    assert ok is True
    assert mount_proc is False
    assert "container-nested" in detail
    assert len(calls) == 2

    nested_sandbox = BwrapSandbox(binary="/usr/bin/bwrap", mount_proc=False)
    wrapped = nested_sandbox.wrap_command(["/usr/bin/python3", "-V"], SandboxSpec(workspace=ws, network_mode="none"))
    assert "--proc" not in wrapped
    assert "--unshare-pid" not in wrapped
    assert "--tmpfs" in wrapped
    assert "--unshare-net" in wrapped
    assert "--die-with-parent" in wrapped

    def _fake_run_apparmor(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            returncode=1, stdout="", stderr="bwrap: Failed to make / slave: Permission denied"
        )

    monkeypatch.setattr(subprocess, "run", _fake_run_apparmor)
    ok2, _, detail2 = BwrapSandbox(binary="/usr/bin/bwrap").probe_capabilities()
    assert ok2 is False
    assert "apparmor-agentforge" in detail2
    clear_sandbox_cache()
