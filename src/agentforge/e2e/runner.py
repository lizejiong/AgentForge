"""E2E Runner lifecycle, process-group termination, worktree isolation, and lease-safe recovery (TD-AF-003 Batch 2C)."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, model_validator

from agentforge.e2e.acceptance import is_report_execution_complete
from agentforge.e2e.models import (
    E2eAcceptanceManifestV1,
    E2eAcceptanceSnapshot,
    E2eCounts,
    E2eReportSummaryV1,
    E2eRunDetail,
    E2eRunStatus,
    E2eRunSummary,
)
from agentforge.e2e.snapshot import snapshots_match
from agentforge.kernel.lock import (
    RunLockBusyError,
    TerminationResult,
    is_pgid_alive,
    terminate_pgid_and_verify,
)
from agentforge.kernel.store import new_id

if TYPE_CHECKING:
    from agentforge.requirements.store import RequirementStore

_SAFE_HOST_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "TZ",
    "TMPDIR",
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
    dev_server_command: list[str] | None = None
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
        return self

    def resolved_frontend_service_mode(self) -> Literal["external", "managed"]:
        if self.frontend_service_mode is not None:
            return self.frontend_service_mode
        return "managed" if self.dev_server_command else "external"


class E2eRunLease:
    """Non-blocking POSIX flock lease protecting a single E2E run or worktree."""

    def __init__(self, lock_file: Path) -> None:
        self.lock_file = lock_file
        self._fd: int | None = None

    def acquire(self) -> None:
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise RunLockBusyError(run_id=self.lock_file.stem) from exc
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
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


def _prepare_node_modules(repo_path: Path, worktree_path: Path) -> Callable[[], None]:
    """Reuse main repo's node_modules via temporary symlink when worktree lacks one."""
    wt_nm = worktree_path / "node_modules"
    repo_nm = repo_path / "node_modules"
    if wt_nm.exists() or wt_nm.is_symlink() or not repo_nm.is_dir():
        return lambda: None
    wt_nm.symlink_to(repo_nm, target_is_directory=True)

    def _cleanup() -> None:
        if wt_nm.is_symlink():
            wt_nm.unlink(missing_ok=True)

    return _cleanup


def _resolve_af_e2e_cmd(worktree_path: Path) -> list[str]:
    bin_path = worktree_path / "node_modules" / ".bin" / "af-e2e"
    if bin_path.exists():
        return [str(bin_path), "run"]
    return ["yarn", "--silent", "af-e2e", "run"]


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
    return env


def _build_dev_server_env(config: E2eRunConfig) -> dict[str, str]:
    """Build isolated environment for managed frontend dev server (never inherits E2E test secrets)."""
    env: dict[str, str] = {}
    for key in _SAFE_HOST_ENV_KEYS:
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(config.dev_server_env)
    return env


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
        self.pid: int | None = None
        self.pgid: int | None = None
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
        if await asyncio.to_thread(_is_port_open, ready_url) or await asyncio.to_thread(
            _probe_http_ready, ready_url
        ):
            raise RuntimeError(
                f"Port/URL {ready_url} is already occupied; refusing to silently reuse an unmanaged "
                "service in managed mode. Use frontend_service_mode='external' for user-provided services."
            )

        log_path = self.config.output_dir / "dev-server.log"
        self._proc = await asyncio.create_subprocess_exec(
            *self.config.dev_server_command,
            cwd=str(self.config.worktree_path),
            env=_build_dev_server_env(self.config),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        self.pid = self._proc.pid
        self.pgid = os.getpgid(self._proc.pid)
        if self._on_started is not None:
            self._on_started(self.pid, self.pgid)
        self._log_task = asyncio.create_task(self._pump_redacted_log(log_path))

        deadline = asyncio.get_running_loop().time() + self.config.dev_server_ready_timeout_sec
        while asyncio.get_running_loop().time() < deadline:
            if self._proc.returncode is not None:
                raise RuntimeError(
                    f"Local dev server exited prematurely with code {self._proc.returncode}"
                )
            if await asyncio.to_thread(_probe_http_ready, ready_url):
                return
            await asyncio.sleep(0.15)
        raise TimeoutError(
            f"Local dev server did not become ready at {ready_url} within {self.config.dev_server_ready_timeout_sec}s"
        )

    async def stop(self) -> tuple[bool, TerminationResult | None]:
        """Stop managed dev server (no-op for external services). Returns `(reaped, term_res)`."""
        if not self.managed or self._proc is None:
            return True, None
        term_res: TerminationResult | None = None
        try:
            if self.pgid is not None and (
                self._proc.returncode is None or is_pgid_alive(self.pgid)
            ):
                term_res = await terminate_pgid_and_verify(self.pgid, self.config.worktree_path)
            if self._proc.returncode is None:
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                except (TimeoutError, ProcessLookupError):
                    pass
        finally:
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


def _write_pid_file(output_dir: Path, payload: dict[str, Any]) -> Path:
    pid_file = output_dir / "runner.pid.json"
    pid_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return pid_file


def _read_pid_file(output_dir: Path) -> dict[str, Any] | None:
    pid_file = output_dir / "runner.pid.json"
    if not pid_file.is_file():
        return None
    try:
        data = json.loads(pid_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _remove_pid_file(output_dir: Path) -> None:
    (output_dir / "runner.pid.json").unlink(missing_ok=True)


def _validate_report_identity(
    config: E2eRunConfig,
    report: E2eReportSummaryV1,
    returncode: int | None,
) -> str | None:
    """Verify subprocess exit code and report identity match `config`; return error string if invalid."""
    if returncode not in (0, 1):
        return f"Runner exited with unexpected code {returncode}."
    if report.e2e_run_id != config.e2e_run_id:
        return (
            f"Report e2e_run_id mismatch: expected {config.e2e_run_id!r}, got {report.e2e_run_id!r}"
        )
    if report.requirement_id != config.requirement_id:
        return (
            f"Report requirement_id mismatch: expected {config.requirement_id!r}, got {report.requirement_id!r}"
        )
    if config.purpose == "acceptance":
        if config.snapshot is not None:
            if report.snapshot is None:
                return "Formal acceptance report is missing snapshot."
            if not snapshots_match(report.snapshot, config.snapshot):
                return "Report snapshot mismatch with dispatched manifest."
        if report.repo_id is None:
            return "Formal acceptance report is missing repo_id."
    if report.repo_id is not None and report.repo_id != config.repo_id:
        return f"Report repo_id mismatch: expected {config.repo_id!r}, got {report.repo_id!r}"
    if report.scope is not None and report.scope != config.scope:
        return f"Report scope mismatch: expected {config.scope!r}, got {report.scope!r}"
    if (
        report.base_url is not None
        and report.base_url.rstrip("/") != config.base_url.rstrip("/")
    ):
        return (
            f"Report base_url mismatch: expected {config.base_url!r}, got {report.base_url!r}"
        )
    if returncode == 0 and (report.counts.failed > 0 or report.counts.error > 0):
        return "Runner exited 0 despite failed/error cases in summary.json."
    if (
        returncode == 1
        and report.execution_status == "completed"
        and report.counts.failed == 0
        and report.counts.error == 0
    ):
        return "Runner exited 1 despite zero failed/error cases in summary.json."
    return None


def _build_summary_from_report(
    config: E2eRunConfig,
    *,
    sequence: int,
    report: E2eReportSummaryV1,
) -> tuple[E2eRunSummary, E2eRunDetail]:
    execution_complete = is_report_execution_complete(report)
    if report.execution_status == "interrupted":
        run_status: E2eRunStatus = "interrupted"
        execution_complete = False
    elif report.counts.error > 0:
        run_status = "error"
    elif report.counts.failed > 0:
        run_status = "failed"
    else:
        run_status = "passed"

    required_ids = list(config.required_case_ids)
    case_map = {c.case_id: c for c in report.cases}
    matched_required = [cid for cid in required_ids if cid in case_map]
    missing_required = [cid for cid in required_ids if cid not in case_map]
    skipped_required = [cid for cid in matched_required if case_map[cid].status == "skipped"]
    required_all_passed = (
        bool(required_ids)
        and not missing_required
        and not skipped_required
        and all(case_map[cid].status == "passed" for cid in matched_required)
    )

    # Preserve report's own identity fields strictly; never patch missing snapshot/repo_id from config.
    summary = E2eRunSummary(
        e2e_run_id=report.e2e_run_id,
        sequence=sequence,
        requirement_id=report.requirement_id,
        repo_id=(report.repo_id or "").strip(),
        purpose=config.purpose,
        origin="local_run",
        scope=report.scope or "req",
        base_url=(report.base_url or "").strip(),
        auth_mode=report.auth_mode or "none",
        status=run_status,
        counts=report.counts,
        duration_ms=report.duration_ms,
        snapshot=report.snapshot,
        environment_confirmed=config.environment_confirmed,
        execution_complete=execution_complete,
        planned_case_count=report.planned_case_count,
        matched_required_case_ids=matched_required,
        missing_required_case_ids=missing_required,
        skipped_required_case_ids=skipped_required,
        required_all_passed=required_all_passed,
        parent_run_id=config.parent_run_id,
        report_dir=str(config.output_dir),
        started_at=report.started_at,
        finished_at=report.finished_at,
    )
    return summary, E2eRunDetail(summary=summary, cases=report.cases)


async def _terminate_and_reap(
    proc: asyncio.subprocess.Process | None,
    pgid: int | None,
    worktree_path: Path,
) -> TerminationResult | None:
    term_res: TerminationResult | None = None
    if pgid is not None and (proc is None or proc.returncode is None or is_pgid_alive(pgid)):
        term_res = await terminate_pgid_and_verify(pgid, worktree_path)
    if proc is not None and proc.returncode is None:
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except (TimeoutError, ProcessLookupError):
            pass
    return term_res


class E2eRunner:
    """Drives local `af-e2e run` subprocesses under process-group isolation and SQLite state tracking."""

    def __init__(self, store: RequirementStore) -> None:
        self.store = store
        self._active: dict[tuple[str, str], _ActiveProcess] = {}

    async def execute(self, config: E2eRunConfig) -> E2eRunSummary:
        config.output_dir.mkdir(parents=True, exist_ok=True)
        wt_hash = hashlib.sha256(str(config.worktree_path.resolve()).encode("utf-8")).hexdigest()[:16]
        worktree_lease = E2eRunLease(self.store.root / "e2e_locks" / f"wt_{wt_hash}.lock")
        run_lease = E2eRunLease(config.output_dir / "runner.lock")

        worktree_lease.acquire()
        try:
            run_lease.acquire()
        except Exception:
            worktree_lease.release()
            raise

        started_at = datetime.now(timezone.utc)
        secrets = _collect_secret_values({**config.env_overrides, **config.dev_server_env})
        cache_dir = config.cache_dir or (config.output_dir / "cache")
        cache_dir.mkdir(parents=True, exist_ok=True)

        def cleanup_nm() -> None:
            return None

        pid_payload: dict[str, Any] = {
            "requirement_id": config.requirement_id,
            "e2e_run_id": config.e2e_run_id,
            "worktree_path": str(config.worktree_path),
            "dev_server_managed": False,
        }

        def _on_dev_server_started(dev_pid: int, dev_pgid: int) -> None:
            pid_payload["dev_server_managed"] = True
            pid_payload["dev_server_pid"] = dev_pid
            pid_payload["dev_server_pgid"] = dev_pgid
            _write_pid_file(config.output_dir, pid_payload)

        dev_server = _ManagedDevServer(config, secrets=secrets, on_started=_on_dev_server_started)
        key = (config.requirement_id, config.e2e_run_id)
        proc: asyncio.subprocess.Process | None = None
        pgid: int | None = None
        term_res: TerminationResult | None = None
        run_created = False
        running: E2eRunSummary | None = None

        try:
            queued = E2eRunSummary(
                e2e_run_id=config.e2e_run_id,
                sequence=1,
                requirement_id=config.requirement_id,
                repo_id=config.repo_id,
                purpose=config.purpose,
                origin="local_run",
                scope=config.scope,
                base_url=config.base_url,
                status="queued",
                counts=E2eCounts(),
                snapshot=config.snapshot,
                environment_confirmed=config.environment_confirmed,
                execution_complete=False,
                parent_run_id=config.parent_run_id,
                report_dir=str(config.output_dir),
                started_at=started_at,
                finished_at=None,
            )
            existing_queued: E2eRunSummary | None = None
            try:
                existing_summary, _ = self.store.get_e2e_run(
                    config.requirement_id, config.e2e_run_id
                )
                if existing_summary.status == "queued":
                    existing_queued = existing_summary
            except KeyError:
                existing_queued = None

            if existing_queued is not None:
                saved_queued = existing_queued
                run_created = True
                seq = saved_queued.sequence
            else:
                saved_queued = self.store.create_e2e_run(queued)
                run_created = True
                seq = saved_queued.sequence

            running = saved_queued.model_copy(update={"status": "running"})
            self.store.update_e2e_run_state(running)

            cleanup_nm = _prepare_node_modules(config.repo_path, config.worktree_path)
            await dev_server.ensure_ready()

            manifest_path: Path | None = None
            if config.snapshot is not None and config.required_case_ids:
                manifest = E2eAcceptanceManifestV1(
                    requirement_id=config.requirement_id,
                    repo_id=config.repo_id,
                    snapshot=config.snapshot,
                    required_case_ids=config.required_case_ids,
                )
                manifest_path = config.output_dir / "manifest.json"
                manifest_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")

            cmd = [
                *_resolve_af_e2e_cmd(config.worktree_path),
                "--requirement",
                config.requirement_id,
                "--scope",
                config.scope,
                "--output-dir",
                str(config.output_dir),
                "--cache-dir",
                str(cache_dir),
            ]
            if manifest_path is not None:
                cmd.extend(["--manifest", str(manifest_path)])
            nodes_module = config.nodes_module
            if not nodes_module:
                default_nodes = config.worktree_path / "e2e" / "nodes" / "index.mjs"
                if default_nodes.is_file():
                    nodes_module = str(default_nodes)
            if nodes_module:
                cmd.extend(["--nodes-module", nodes_module])
            for cid in config.case_ids:
                cmd.extend(["--case-id", cid])
            for tag in config.tags:
                cmd.extend(["--tag", tag])
            if config.grep:
                cmd.extend(["--grep", config.grep])

            env = _build_child_env(config, cache_dir)
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(config.worktree_path),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            pgid = os.getpgid(proc.pid)
            active = _ActiveProcess(
                requirement_id=config.requirement_id,
                e2e_run_id=config.e2e_run_id,
                pgid=pgid,
                worktree_path=config.worktree_path,
            )
            self._active[key] = active
            pid_payload["pid"] = proc.pid
            pid_payload["pgid"] = pgid
            _write_pid_file(config.output_dir, pid_payload)

            comm_task = asyncio.create_task(proc.communicate())
            cancel_task = asyncio.create_task(active.cancel_event.wait())
            done, _ = await asyncio.wait(
                {comm_task, cancel_task},
                timeout=config.timeout_sec,
                return_when=asyncio.FIRST_COMPLETED,
            )

            if active.canceled:
                if not comm_task.done():
                    comm_task.cancel()
                    try:
                        await comm_task
                    except (asyncio.CancelledError, ProcessLookupError):
                        pass
                cancel_task.cancel()
                term_res = await _terminate_and_reap(proc, pgid, config.worktree_path)
                finished_at = max(datetime.now(timezone.utc), started_at)
                canceled_summary = running.model_copy(
                    update={
                        "status": "canceled",
                        "execution_complete": False,
                        "finished_at": finished_at,
                        "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
                    }
                )
                return self.store.update_e2e_run_state(canceled_summary)

            if comm_task not in done:
                cancel_task.cancel()
                comm_task.cancel()
                try:
                    await comm_task
                except (asyncio.CancelledError, ProcessLookupError):
                    pass
                term_res = await _terminate_and_reap(proc, pgid, config.worktree_path)
                finished_at = max(datetime.now(timezone.utc), started_at)
                timed_out_summary = running.model_copy(
                    update={
                        "status": "timed_out",
                        "execution_complete": False,
                        "error_message": f"E2E runner timed out after {config.timeout_sec}s.",
                        "finished_at": finished_at,
                        "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
                    }
                )
                return self.store.update_e2e_run_state(timed_out_summary)

            cancel_task.cancel()
            _, stderr_bytes = comm_task.result()
            stderr_text = redact_secrets(
                stderr_bytes.decode("utf-8", errors="replace").strip(), secrets
            )

            summary_path = config.output_dir / "summary.json"
            if proc.returncode not in (0, 1):
                finished_at = max(datetime.now(timezone.utc), started_at)
                err_summary = running.model_copy(
                    update={
                        "status": "error",
                        "execution_complete": False,
                        "error_message": (
                            stderr_text[:500]
                            if stderr_text
                            else f"Runner exited with unexpected code {proc.returncode}"
                        ),
                        "finished_at": finished_at,
                        "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
                    }
                )
                return self.store.update_e2e_run_state(err_summary)

            if summary_path.is_file():
                report = E2eReportSummaryV1.model_validate_json(
                    summary_path.read_text(encoding="utf-8")
                )
                identity_err = _validate_report_identity(config, report, proc.returncode)
                if identity_err is not None:
                    finished_at = max(datetime.now(timezone.utc), started_at)
                    mismatch_summary = running.model_copy(
                        update={
                            "status": "error",
                            "execution_complete": False,
                            "error_message": redact_secrets(identity_err, secrets)[:500],
                            "finished_at": finished_at,
                            "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
                        }
                    )
                    return self.store.update_e2e_run_state(mismatch_summary)

                final_summary, detail = _build_summary_from_report(
                    config, sequence=seq, report=report
                )
                return self.store.update_e2e_run_state(final_summary, detail=detail)

            finished_at = max(datetime.now(timezone.utc), started_at)
            err_summary = running.model_copy(
                update={
                    "status": "error",
                    "execution_complete": False,
                    "error_message": (
                        stderr_text[:500]
                        if stderr_text
                        else f"Runner exited with code {proc.returncode} without summary.json"
                    ),
                    "finished_at": finished_at,
                    "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
                }
            )
            return self.store.update_e2e_run_state(err_summary)
        except asyncio.CancelledError:
            term_res = await asyncio.shield(_terminate_and_reap(proc, pgid, config.worktree_path))
            if run_created and running is not None:
                finished_at = max(datetime.now(timezone.utc), started_at)
                try:
                    self.store.update_e2e_run_state(
                        running.model_copy(
                            update={
                                "status": "canceled",
                                "execution_complete": False,
                                "error_message": "Runner task was canceled.",
                                "finished_at": finished_at,
                            }
                        )
                    )
                except (KeyError, ValueError):
                    pass
            raise
        except Exception as exc:
            term_res = await _terminate_and_reap(proc, pgid, config.worktree_path)
            if run_created and running is not None:
                finished_at = max(datetime.now(timezone.utc), started_at)
                try:
                    self.store.update_e2e_run_state(
                        running.model_copy(
                            update={
                                "status": "error",
                                "execution_complete": False,
                                "error_message": redact_secrets(str(exc), secrets)[:500],
                                "finished_at": finished_at,
                            }
                        )
                    )
                except (KeyError, ValueError):
                    pass
            raise
        finally:
            self._active.pop(key, None)
            dev_reaped, dev_term_res = await asyncio.shield(dev_server.stop())
            cleanup_nm()
            # Only delete PID file after confirming both runner & managed dev server are reaped and clean.
            proc_reaped = proc is None or proc.returncode is not None
            pgid_clean = term_res is None or term_res.fully_clean
            dev_pgid_clean = dev_term_res is None or dev_term_res.fully_clean
            if proc_reaped and pgid_clean and dev_reaped and dev_pgid_clean:
                _remove_pid_file(config.output_dir)
            run_lease.release()
            worktree_lease.release()

    async def cancel(self, requirement_id: str, e2e_run_id: str) -> bool:
        """Request cooperative/process-group cancellation for an active run."""
        active = self._active.get((requirement_id, e2e_run_id))
        if active is None:
            return False
        active.canceled = True
        active.cancel_event.set()
        await terminate_pgid_and_verify(active.pgid, active.worktree_path)
        return True


async def recover_stale_e2e_runs(
    store: RequirementStore,
    output_root: Path,
) -> list[E2eRunSummary]:
    """Lease-safe startup recovery (R18): never batch-reset; acquire lease, verify pgids, mark interrupted."""
    recovered: list[E2eRunSummary] = []
    candidates = store.list_incomplete_e2e_runs()
    for candidate in candidates:
        run_output_dir = (
            Path(candidate.report_dir)
            if candidate.report_dir
            else output_root / candidate.requirement_id / candidate.e2e_run_id
        )
        lease = E2eRunLease(run_output_dir / "runner.lock")
        try:
            lease.acquire()
        except RunLockBusyError:
            continue

        try:
            latest, _ = store.get_e2e_run(candidate.requirement_id, candidate.e2e_run_id)
            if latest.status not in {"queued", "running"}:
                continue

            term_res: TerminationResult | None = None
            dev_term_res: TerminationResult | None = None
            pid_info = _read_pid_file(run_output_dir)
            if pid_info is not None:
                pgid = pid_info.get("pgid")
                wt_raw = pid_info.get("worktree_path")
                wt_path = Path(wt_raw) if isinstance(wt_raw, str) and wt_raw else None
                if isinstance(pgid, int) and pgid > 0 and is_pgid_alive(pgid):
                    term_res = await terminate_pgid_and_verify(pgid, wt_path)
                if pid_info.get("dev_server_managed") is True:
                    dev_pgid = pid_info.get("dev_server_pgid")
                    if isinstance(dev_pgid, int) and dev_pgid > 0 and is_pgid_alive(dev_pgid):
                        dev_term_res = await terminate_pgid_and_verify(dev_pgid, wt_path)

            interrupted = latest.model_copy(
                update={
                    "status": "interrupted",
                    "execution_complete": False,
                    "finished_at": max(datetime.now(timezone.utc), latest.started_at),
                    "error_message": "Runner interrupted before completion; recovered via lease check.",
                }
            )
            saved = store.update_e2e_run_state(interrupted)
            runner_clean = term_res is None or term_res.fully_clean
            dev_clean = dev_term_res is None or dev_term_res.fully_clean
            if runner_clean and dev_clean:
                _remove_pid_file(run_output_dir)
            recovered.append(saved)
        finally:
            lease.release()
    return recovered


def cleanup_e2e_artifacts(
    store: RequirementStore,
    requirement_id: str,
    *,
    keep_last: int = 10,
) -> list[Path]:
    """Rolling cleanup of old E2E output directories beyond `keep_last` (diagnostic runs pruned first)."""
    import shutil

    runs = store.list_e2e_runs(requirement_id)
    if len(runs) <= keep_last:
        return []
    excess = len(runs) - keep_last
    ordered = sorted(
        runs,
        key=lambda r: (0 if r.purpose == "diagnostic" else 1, r.sequence),
    )
    removed: list[Path] = []
    for run in ordered[:excess]:
        if run.status in {"queued", "running"} or not run.report_dir:
            continue
        target = Path(run.report_dir)
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            removed.append(target)
    return removed
