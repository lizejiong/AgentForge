"""E2E Runner lifecycle, process-group termination, worktree isolation, and lease-safe recovery (TD-AF-003 Batch 2C)."""

from __future__ import annotations

import asyncio
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field, model_validator

from agentforge.config.argv import Argv
from agentforge.config.loader import without_provider_credentials
from agentforge.config.toolchains import apply_tools
from agentforge.e2e._dynamic_port import listener_identity, managed_url
from agentforge.e2e.models import (
    E2eAcceptanceSnapshot,
)
from agentforge.kernel import file_lock, process
from agentforge.kernel.lock import (
    RunLockBusyError,
    TerminationResult,
    get_process_start_time,
    is_pgid_alive,
    terminate_pgid_and_verify,
)
from agentforge.kernel.store import new_id

if TYPE_CHECKING:
    pass

_SAFE_HOST_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SystemRoot",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "NODE_EXTRA_CA_CERTS",
    "TERM",
    "NODE_ENV",
    "PLAYWRIGHT_BROWSERS_PATH",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)

_SENSITIVE_KEY_RE = re.compile(r"(SECRET|TOKEN|PASSWORD|PASS|COOKIE|API_KEY)", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]+", re.IGNORECASE)
_COOKIE_HEADER_RE = re.compile(r"((?:Set-)?Cookie:\s*)[^\r\n]+", re.IGNORECASE)
_URL_CREDS_RE = re.compile(r"(https?://)([^:@/\s]+):([^@/\s]+)@")


def _collect_secret_values(env_overrides: dict[str, str]) -> list[str]:
    secrets: list[str] = []
    for key, val in env_overrides.items():
        if not val:
            continue
        if _SENSITIVE_KEY_RE.search(key):
            secrets.append(val)
            if "COOKIE" in key.upper():
                for part in val.split(";"):
                    trimmed = part.strip()
                    if trimmed:
                        secrets.append(trimmed)
                        if "=" in trimmed:
                            _, cval = trimmed.split("=", 1)
                            if len(cval.strip()) >= 4:
                                secrets.append(cval.strip())
    return sorted({s for s in secrets if len(s) >= 4}, key=len, reverse=True)


def redact_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Redact sensitive tokens, passwords, cookies, and URL credentials from persisted text."""
    if not text:
        return text
    out = _BEARER_RE.sub(r"\1***", text)
    out = _COOKIE_HEADER_RE.sub(r"\1***", out)
    out = _URL_CREDS_RE.sub(r"\1\2:***@", out)
    for secret in sorted({s for s in extra_secrets if len(s) >= 4}, key=len, reverse=True):
        out = out.replace(secret, "***")
    return out


class E2eRunConfig(BaseModel):
    """Execution configuration for a single E2E runner invocation."""

    requirement_id: str = Field(min_length=1)
    e2e_run_id: str = Field(default_factory=lambda: new_id("e2e"))
    repo_id: str = Field(min_length=1)
    repo_path: Path
    worktree_path: Path
    output_dir: Path
    cache_dir: Path | None = None
    nodes_module: str | None = None
    install_commands: list[Argv] | None = None
    purpose: Literal["acceptance", "diagnostic"] = "acceptance"
    scope: Literal["req", "p0", "all"] = "req"
    base_url: str = Field(min_length=1)
    environment_confirmed: bool = False
    snapshot: E2eAcceptanceSnapshot | None = None
    required_case_ids: list[str] = Field(default_factory=list)
    parent_run_id: str | None = None
    case_ids: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    grep: str = ""
    timeout_sec: float = Field(default=600.0, gt=0)
    env_overrides: dict[str, str] = Field(default_factory=dict)
    frontend_service_mode: Literal["external", "managed"] | None = None
    managed_port_mode: Literal["fixed", "auto"] = "fixed"
    dev_server_command: Argv | None = None
    dev_server_env: dict[str, str] = Field(default_factory=dict)
    dev_server_ready_url: str | None = None
    dev_server_ready_timeout_sec: float = Field(default=30.0, gt=0)

    @model_validator(mode="after")
    def _validate_acceptance_requirements(self) -> E2eRunConfig:
        if self.purpose == "acceptance":
            if self.snapshot is None:
                raise ValueError("Formal acceptance run requires a dispatched snapshot.")
            if not self.required_case_ids:
                raise ValueError("Formal acceptance run requires non-empty required_case_ids.")
        if self.frontend_service_mode == "managed":
            if self.dev_server_command is not None and not [
                part for part in self.dev_server_command if part.strip()
            ]:
                raise ValueError("Managed frontend mode requires a non-empty dev_server_command.")
        if self.resolved_frontend_service_mode() == "managed" and self.managed_port_mode == "auto":
            managed_url(self.base_url, 18000)
            managed_url(self.dev_server_ready_url or self.base_url, 18000)
            login = self.env_overrides.get("E2E_LOGIN_URL", "")
            if "{AF_E2E_PORT}" in login or "{AF_E2E_HOST}" in login:
                managed_url(login, 18000)
        return self

    def resolved_frontend_service_mode(self) -> Literal["external", "managed"]:
        if self.frontend_service_mode is not None:
            return self.frontend_service_mode
        return "managed" if self.dev_server_command else "external"


class E2eRunLease:
    """Non-blocking OS file lease protecting a single E2E run or worktree."""

    def __init__(self, lock_file: Path) -> None:
        self.lock_file = lock_file
        self._fd: int | None = None

    def acquire(self) -> None:
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            file_lock.acquire(fd)
        except OSError as exc:
            os.close(fd)
            if not isinstance(exc, BlockingIOError):
                raise
            raise RunLockBusyError(run_id=self.lock_file.stem) from exc
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            try:
                file_lock.release(self._fd)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> E2eRunLease:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


@dataclass
class _ActiveProcess:
    requirement_id: str
    e2e_run_id: str
    pgid: int
    worktree_path: Path
    canceled: bool = False
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)


def _build_child_env(config: E2eRunConfig, cache_dir: Path) -> dict[str, str]:
    """Build restricted environment for af-e2e without leaking unrelated host secrets."""
    env: dict[str, str] = {}
    for key in _SAFE_HOST_ENV_KEYS:
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(config.env_overrides)
    env["E2E_BASE_URL"] = config.base_url
    env["E2E_RUN_ID"] = config.e2e_run_id
    env["E2E_REQUIREMENT_ID"] = config.requirement_id
    env["E2E_REPO_ID"] = config.repo_id
    env["E2E_OUTPUT_DIR"] = str(config.output_dir)
    env["E2E_CACHE_DIR"] = str(cache_dir)
    return without_provider_credentials(env)


def _build_dev_server_env(config: E2eRunConfig) -> dict[str, str]:
    """Build isolated environment for managed frontend dev server (never inherits E2E test secrets)."""
    env: dict[str, str] = {}
    for key in _SAFE_HOST_ENV_KEYS:
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(config.dev_server_env)
    apply_tools(env)
    return without_provider_credentials(env)


def _is_port_open(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname
    if not host:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _probe_http_ready(url: str) -> bool:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            return int(resp.status) < 500
    except urllib.error.HTTPError as exc:
        return int(exc.code) < 500
    except Exception:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _probe_strict_ready(url: str) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(url, timeout=1.5) as response:
            return 200 <= int(response.status) < 300
    except (OSError, urllib.error.URLError):
        return False


class _ManagedDevServer:
    """Starts and tears down an AgentForge-managed local frontend dev server (e.g. `yarn dev`).

    Explicitly separated from user-provided external services (`frontend_service_mode='external'`).
    In `managed` mode, refuses to silently reuse an already-occupied port.
    """

    def __init__(
        self,
        config: E2eRunConfig,
        *,
        secrets: Sequence[str] = (),
        on_started: Callable[[int, int], None] | None = None,
    ) -> None:
        self.config = config
        self.managed = config.resolved_frontend_service_mode() == "managed"
        self._secrets = list(secrets)
        self._on_started = on_started
        self._proc: asyncio.subprocess.Process | None = None
        self._spawn_pending = False
        self.pid: int | None = None
        self.pgid: int | None = None
        self._start_identity: str | None = None
        self.ready_listener: tuple[int, str] | None = None
        self._log_task: asyncio.Task[None] | None = None

    async def _pump_redacted_log(self, log_path: Path) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        with open(log_path, "w", encoding="utf-8") as handle:
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace")
                handle.write(redact_secrets(text, self._secrets))
                handle.flush()

    async def ensure_ready(self) -> None:
        if not self.managed:
            return
        if not self.config.dev_server_command:
            raise ValueError("frontend_service_mode='managed' requires dev_server_command.")

        ready_url = self.config.dev_server_ready_url or self.config.base_url
        # Never silently reuse an already-occupied port in managed mode (could belong to another project).
        probe = _probe_strict_ready if self.config.managed_port_mode == "auto" else _probe_http_ready
        if await asyncio.to_thread(_is_port_open, ready_url) or await asyncio.to_thread(probe, ready_url):
            raise RuntimeError(
                f"Port/URL {ready_url} is already occupied; refusing to silently reuse an unmanaged "
                "service in managed mode. Use frontend_service_mode='external' for user-provided services."
            )

        log_path = self.config.output_dir / "dev-server.log"
        self._spawn_pending = True
        self._proc = await process.spawn(
            *self.config.dev_server_command,
            cwd=str(self.config.worktree_path),
            env=_build_dev_server_env(self.config),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._spawn_pending = False
        self.pid = self._proc.pid
        self.pgid = self._proc.pid
        self._start_identity = get_process_start_time(self._proc.pid)
        if self._on_started is not None:
            self._on_started(self.pid, self.pgid)
        self._log_task = asyncio.create_task(self._pump_redacted_log(log_path))

        deadline = asyncio.get_running_loop().time() + self.config.dev_server_ready_timeout_sec
        while asyncio.get_running_loop().time() < deadline:
            if self._proc.returncode is not None:
                raise RuntimeError(
                    f"Local dev server exited prematurely with code {self._proc.returncode}"
                )
            listener = await asyncio.to_thread(self.listener_identity) if self.config.managed_port_mode == "auto" else None
            if self.config.managed_port_mode == "auto" and listener is None:
                await asyncio.sleep(0.15)
                continue
            if await asyncio.to_thread(probe, ready_url):
                if self.config.managed_port_mode == "auto":
                    if await asyncio.to_thread(self.listener_identity) != listener:
                        continue
                    self.ready_listener = listener
                return
            await asyncio.sleep(0.15)
        raise TimeoutError(
            f"Local dev server did not become ready at {ready_url} within {self.config.dev_server_ready_timeout_sec}s"
        )

    def listener_identity(self) -> tuple[int, str] | None:
        port = urllib.parse.urlparse(self.config.base_url).port
        if self.pid and port and self._proc and self._proc.returncode is None:
            return listener_identity(self.pid, self._start_identity, port)
        return None

    def listener_owned(self) -> bool:
        if not self.managed or self.config.managed_port_mode != "auto":
            return True
        return self.ready_listener is not None and self.listener_identity() == self.ready_listener

    async def stop(self) -> tuple[bool, TerminationResult | None]:
        """Stop managed dev server (no-op for external services). Returns `(reaped, term_res)`."""
        if not self.managed or self._proc is None:
            return not self._spawn_pending, None
        term_res: TerminationResult | None = None
        try:
            if self.pgid is not None and (
                self._proc.returncode is None or is_pgid_alive(self.pgid)
            ):
                if self._proc.returncode is None and get_process_start_time(self._proc.pid) == self._start_identity and self._start_identity:
                    term_res = await terminate_pgid_and_verify(self.pgid, self.config.worktree_path)
                else:
                    # The group ID may now belong to an unrelated process.
                    term_res = TerminationResult(pgid_exited=False, remaining_dir_pids=[])
            if self._proc.returncode is None:
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                except (TimeoutError, ProcessLookupError):
                    pass
        finally:
            process.release(self._proc.pid)
            if self._log_task is not None:
                try:
                    await asyncio.wait_for(self._log_task, timeout=1.0)
                except (TimeoutError, asyncio.CancelledError):
                    self._log_task.cancel()
                    try:
                        await self._log_task
                    except asyncio.CancelledError:
                        pass
                self._log_task = None
        return self._proc.returncode is not None, term_res
