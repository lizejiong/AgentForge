"""OS file-lock based RunLock, process identity verification, and directory occupancy checks."""

from __future__ import annotations

import asyncio
import errno
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agentforge.kernel import file_lock, process
from agentforge.kernel.store import ActivePgidEntry, RunLockRecord, StateStore, utc_now_iso

HEARTBEAT_INTERVAL_SEC = 5.0
HEARTBEAT_STALE_WARN_SEC = 15.0


class RunLockBusyError(RuntimeError):
    """Raised when another live executor holds the OS file lock for a run."""

    def __init__(
        self,
        run_id: str,
        owner_pid: int | None = None,
        possibly_stuck: bool = False,
        message: str | None = None,
    ) -> None:
        self.run_id = run_id
        self.owner_pid = owner_pid
        self.possibly_stuck = possibly_stuck
        if message is None:
            if possibly_stuck and owner_pid:
                message = f"Run {run_id} is locked by PID {owner_pid} (原执行器可能卡住，拒绝强行接管)"
            elif owner_pid:
                message = f"Run {run_id} is currently active (locked by PID {owner_pid})"
            else:
                message = f"Run {run_id} is currently locked by another process"
        super().__init__(message)


def get_process_start_time(pid: int) -> str | None:
    """Return a stable OS process start-time token for PID identity verification.

    On Linux, reads /proc/<pid>/stat field 22 (starttime in clock ticks since boot).
    On macOS/other POSIX, falls back to `ps -o lstart= -p <pid>`.
    """
    if os.name == "nt":
        return process.windows_start_time(pid)
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            content = stat_path.read_text(encoding="utf-8", errors="ignore")
            # Field 2 (comm) is enclosed in parentheses and may contain spaces/parens.
            rparen = content.rfind(")")
            if rparen != -1:
                fields = content[rparen + 2 :].split()
                # Field 3 is index 0; field 22 (starttime) is index 19.
                if len(fields) > 19:
                    domain_file = os.environ.get("AGENTFORGE_RUNTIME_ID_FILE")
                    domain = Path(domain_file).read_text(encoding="ascii").strip() if domain_file else (
                        os.environ.get("AGENTFORGE_RUNTIME_ID")
                    )
                    if domain_file and not domain:
                        return None
                    prefix = f"{domain}:" if domain else ""
                    return f"{prefix}linux:{fields[19]}"
        except OSError:
            return None

    if Path("/proc/self/stat").is_file():
        return None

    # Fallback for macOS / non-procfs POSIX
    try:
        res = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        out = res.stdout.strip()
        if res.returncode == 0 and out:
            return f"ps:{out}"
    except Exception:
        pass
    return None


def is_pid_matching(pid: int, expected_start_time: str) -> bool:
    """Return True iff PID is alive AND matches the recorded process start_time."""
    actual = get_process_start_time(pid)
    return actual is not None and actual == expected_start_time


def is_pgid_alive(pgid: int) -> bool:
    """Return True if any process in process group `pgid` still exists."""
    return process.group_alive(pgid)


def find_processes_using_dir(target_dir: Path) -> list[int]:
    """Return PIDs of live processes whose cwd or open file descriptors point inside target_dir.

    Used to prevent deleting a worktree while a setsid/escaped descendant process is still writing to it.
    """
    if os.name == "nt":
        return process.windows_workspace_pids(target_dir)
    if not target_dir.exists():
        return []
    resolved_target = str(target_dir.resolve())
    prefix = resolved_target.rstrip("/") + "/"
    my_pid = os.getpid()
    pids: set[int] = set()

    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == my_pid:
                continue
            # Check /proc/<pid>/cwd
            try:
                cwd = os.readlink(entry / "cwd")
                if cwd == resolved_target or cwd.startswith(prefix):
                    pids.add(pid)
                    continue
            except OSError:
                pass
            # Check /proc/<pid>/fd/*
            fd_dir = entry / "fd"
            try:
                for fd_entry in os.scandir(fd_dir):
                    try:
                        link = os.readlink(fd_entry.path)
                        if link == resolved_target or link.startswith(prefix):
                            pids.add(pid)
                            break
                    except OSError:
                        continue
            except OSError:
                continue
        return sorted(pids)

    # macOS fallback via lsof
    try:
        res = subprocess.run(
            ["lsof", "-t", "+D", resolved_target],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        for line in res.stdout.splitlines():
            line = line.strip()
            if line.isdigit():
                pid = int(line)
                if pid != my_pid:
                    pids.add(pid)
    except Exception:
        pass
    return sorted(pids)


@dataclass
class TerminationResult:
    pgid_exited: bool
    remaining_dir_pids: list[int]

    @property
    def fully_clean(self) -> bool:
        return self.pgid_exited and len(self.remaining_dir_pids) == 0


async def terminate_pgid_and_verify(
    pgid: int,
    worktree_path: Path | None = None,
    sigterm_grace_sec: float = 5.0,
    esrch_timeout_sec: float = 3.0,
) -> TerminationResult:
    """Two-phase process group termination + worktree directory occupancy check (TD §3.2)."""
    if os.name == "nt":
        sigterm_grace_sec = 0
    # 1. Send SIGTERM to process group
    try:
        process.signal_group(pgid, force=False)
    except ProcessLookupError:
        pass
    except PermissionError:
        pass

    # Wait up to sigterm_grace_sec for pgid to exit
    deadline = time.monotonic() + sigterm_grace_sec
    while time.monotonic() < deadline:
        if not is_pgid_alive(pgid):
            break
        await asyncio.sleep(0.1)

    # 2. If still alive, escalate to SIGKILL
    if is_pgid_alive(pgid):
        try:
            process.signal_group(pgid, force=True)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass

    # 3. Poll os.killpg(pgid, 0) for ESRCH up to esrch_timeout_sec
    esrch_deadline = time.monotonic() + esrch_timeout_sec
    pgid_exited = not is_pgid_alive(pgid)
    while not pgid_exited and time.monotonic() < esrch_deadline:
        await asyncio.sleep(0.1)
        pgid_exited = not is_pgid_alive(pgid)

    # 4. Check directory occupancy for escaped (e.g. setsid) descendants
    remaining_dir_pids: list[int] = []
    if worktree_path is not None and worktree_path.exists():
        remaining_dir_pids = find_processes_using_dir(worktree_path)

    return TerminationResult(pgid_exited=pgid_exited, remaining_dir_pids=remaining_dir_pids)


@dataclass
class LockInspection:
    locked: bool
    owner_pid: int | None = None
    possibly_stuck: bool = False
    heartbeat_age_sec: float | None = None
    residual_pgids: list[ActivePgidEntry] | None = None


def inspect_run_lock(lock_file: Path, store: StateStore, run_id: str) -> LockInspection:
    """Non-destructively inspect whether a run lock is held and whether heartbeat looks stale."""
    rec = store.get_run_lock(run_id)
    heartbeat_age: float | None = None
    possibly_stuck = False
    if rec is not None:
        try:
            hb_dt = datetime.fromisoformat(rec.heartbeat_at)
            heartbeat_age = max(0.0, (datetime.now(timezone.utc) - hb_dt).total_seconds())
            possibly_stuck = heartbeat_age > HEARTBEAT_STALE_WARN_SEC
        except ValueError:
            pass

    if not lock_file.exists():
        return LockInspection(
            locked=False,
            owner_pid=rec.owner_pid if rec else None,
            possibly_stuck=False,
            heartbeat_age_sec=heartbeat_age,
            residual_pgids=rec.active_pgids if rec else [],
        )

    fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            file_lock.acquire(fd)
            # We got the lock immediately -> nobody holds it
            file_lock.release(fd)
            return LockInspection(
                locked=False,
                owner_pid=rec.owner_pid if rec else None,
                possibly_stuck=False,
                heartbeat_age_sec=heartbeat_age,
                residual_pgids=rec.active_pgids if rec else [],
            )
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return LockInspection(
                    locked=True,
                    owner_pid=rec.owner_pid if rec else None,
                    possibly_stuck=possibly_stuck,
                    heartbeat_age_sec=heartbeat_age,
                    residual_pgids=rec.active_pgids if rec else [],
                )
            raise
    finally:
        os.close(fd)


class RunLock:
    """Per-run exclusive OS file lock.

    Ownership is arbitrated strictly by the OS file lock; heartbeat is informational only
    and NEVER causes takeover while the holding process is still alive.
    """

    def __init__(
        self,
        lock_file: Path,
        store: StateStore,
        run_id: str,
        surface: str = "cli",
    ) -> None:
        self.lock_file = lock_file
        self.store = store
        self.run_id = run_id
        self.surface = surface
        self._fd: int | None = None
        self._active_pgids: list[ActivePgidEntry] = []
        self._heartbeat_task: asyncio.Task[None] | None = None
        self.previous_residual_pgids: list[ActivePgidEntry] = []

    def acquire(self) -> list[ActivePgidEntry]:
        """Acquire the non-blocking exclusive OS file lock.

        Returns any residual active_pgids left over from a crashed previous owner.
        Raises RunLockBusyError if another live process currently holds the lock.
        """
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_file), os.O_RDWR | os.O_CREAT, 0o644)

        try:
            file_lock.acquire(fd)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                rec = self.store.get_run_lock(self.run_id)
                possibly_stuck = False
                if rec:
                    try:
                        age = (datetime.now(timezone.utc) - datetime.fromisoformat(rec.heartbeat_at)).total_seconds()
                        possibly_stuck = age > HEARTBEAT_STALE_WARN_SEC
                    except ValueError:
                        pass
                raise RunLockBusyError(
                    run_id=self.run_id,
                    owner_pid=rec.owner_pid if rec else None,
                    possibly_stuck=possibly_stuck,
                ) from exc
            raise

        self._fd = fd
        prev = self.store.get_run_lock(self.run_id)
        self.previous_residual_pgids = list(prev.active_pgids) if prev else []

        now = utc_now_iso()
        pid = os.getpid()
        start_time = get_process_start_time(pid) or f"pid:{pid}:{now}"
        self._active_pgids = list(self.previous_residual_pgids)
        self.store.upsert_run_lock(
            RunLockRecord(
                run_id=self.run_id,
                owner_pid=pid,
                owner_start_time=start_time,
                surface=self.surface,
                active_pgids=self._active_pgids,
                acquired_at=now,
                heartbeat_at=now,
            )
        )
        return list(self.previous_residual_pgids)

    def start_heartbeat(self) -> None:
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def _heartbeat_loop(self) -> None:
        try:
            while self._fd is not None:
                await asyncio.sleep(HEARTBEAT_INTERVAL_SEC)
                if self._fd is not None:
                    self.store.update_run_lock_heartbeat(self.run_id, utc_now_iso())
        except asyncio.CancelledError:
            pass

    def register_pgid(self, entry: ActivePgidEntry) -> None:
        self._active_pgids = [p for p in self._active_pgids if p.pgid != entry.pgid]
        self._active_pgids.append(entry)
        self.store.update_run_lock_pgids(self.run_id, self._active_pgids)

    def unregister_pgid(self, pgid: int) -> None:
        self._active_pgids = [p for p in self._active_pgids if p.pgid != pgid]
        self.store.update_run_lock_pgids(self.run_id, self._active_pgids)

    @property
    def active_pgids(self) -> list[ActivePgidEntry]:
        return list(self._active_pgids)

    async def cleanup_residual_pgids(self) -> tuple[bool, list[ActivePgidEntry]]:
        """Safely verify identity and terminate residual PGIDs from a crashed executor.

        Returns (all_clean, remaining_unconfirmed_entries).
        """
        remaining: list[ActivePgidEntry] = []
        for entry in list(self._active_pgids):
            wt = Path(entry.worktree_path) if entry.worktree_path else None
            if is_pid_matching(entry.pid, entry.start_time):
                res = await terminate_pgid_and_verify(entry.pgid, worktree_path=wt)
                if res.fully_clean:
                    self.unregister_pgid(entry.pgid)
                else:
                    remaining.append(entry)
            else:
                # PID exited or was reused by an unrelated process; only check worktree occupancy.
                if wt and wt.exists() and find_processes_using_dir(wt):
                    remaining.append(entry)
                else:
                    self.unregister_pgid(entry.pgid)
        return len(remaining) == 0, remaining

    def release(self, keep_record_if_residual: bool = True) -> None:
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            self._heartbeat_task = None
        if self._fd is not None:
            try:
                if not (keep_record_if_residual and self._active_pgids):
                    self.store.delete_run_lock(self.run_id)
            finally:
                try:
                    file_lock.release(self._fd)
                finally:
                    os.close(self._fd)
                    self._fd = None
