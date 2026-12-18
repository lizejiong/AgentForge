"""Process launch and tree ownership for AgentForge-managed commands."""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import sys
import uuid
from pathlib import Path

if os.name == "nt":
    import pywintypes
    import win32api
    import win32job
    import win32process

_jobs: dict[int, object] = {}
_workspaces: dict[int, Path] = {}


class UnsupportedCommandError(ValueError):
    """A located command cannot be launched directly."""


def resolve_argv(
    argv: list[str], env: dict[str, str] | None = None, cwd: str | Path | None = None,
) -> list[str]:
    """Resolve the executable against the child process's cwd and PATH."""
    if not argv or not argv[0]:
        raise ValueError("argv requires a program")

    directory = Path(cwd or Path.cwd()).absolute()
    search_env = env
    if os.name == "nt" and env is not None:
        search_env = {key.upper(): value for key, value in env.items()}
    path = os.pathsep.join(str(directory / entry) for entry in os.get_exec_path(search_env))
    name = argv[0]
    if os.path.dirname(name):
        name = str(directory / name)
    if os.name == "nt" and Path(name).name.lower() in {"npm", "npx"}:
        name += ".cmd"

    program = shutil.which(name, path=path)
    if program is None:
        raise FileNotFoundError(f"Program not found on PATH or at the configured path: {argv[0]}")
    executable = Path(program).absolute()
    if os.name != "nt" or executable.suffix.lower() in {".exe", ".com"}:
        return [str(executable), *argv[1:]]

    if executable.suffix.lower() in {".bat", ".cmd"} and executable.stem.lower() in {"npm", "npx"}:
        node = executable.with_name("node.exe")
        script = executable.parent / "node_modules" / "npm" / "bin" / f"{executable.stem.lower()}-cli.js"
        if node.is_file() and script.is_file():
            return [str(node), str(script), *argv[1:]]
    raise UnsupportedCommandError(
        f"Windows cannot directly start {executable}. Configure a native executable or node.exe and a JS entry."
    )


async def spawn(*argv: str, **kwargs) -> asyncio.subprocess.Process:
    """Start a new process group or a Windows Job Object with kill-on-close."""
    command = resolve_argv(list(argv), kwargs.get("env"), kwargs.get("cwd"))
    if os.name != "nt":
        return await asyncio.create_subprocess_exec(*command, start_new_session=True, **kwargs)

    input_pipe = kwargs.pop("stdin", None) == asyncio.subprocess.PIPE
    job = win32job.CreateJobObject(None, f"AgentForge-{uuid.uuid4().hex}")
    child = None
    try:
        limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        limits["BasicLimitInformation"]["LimitFlags"] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
        # The Windows venv redirector can create a child before Job assignment.
        child = await asyncio.create_subprocess_exec(
            sys._base_executable,
            "-I",
            str(Path(__file__).with_name("_windows_launch.py")),
            *command,
            stdin=asyncio.subprocess.PIPE,
            **kwargs,
        )
        # PROCESS_TERMINATE | PROCESS_SET_QUOTA, required for assignment.
        handle = win32api.OpenProcess(0x0101, False, child.pid)
        try:
            win32job.AssignProcessToJobObject(job, handle)
        finally:
            handle.Close()
        _jobs[child.pid] = job
        _workspaces[child.pid] = Path(kwargs.get("cwd") or Path.cwd()).resolve()
        assert child.stdin is not None
        child.stdin.write(b"1")
        if not input_pipe:
            child.stdin.close()
        asyncio.create_task(_release_after_exit(child, job))
        return child
    except BaseException:
        job.Close()
        if child is not None:
            _jobs.pop(child.pid, None)
            _workspaces.pop(child.pid, None)
            if child.stdin is not None:
                child.stdin.close()
            try:
                child.kill()
            except ProcessLookupError:
                pass
            await child.communicate()
        raise


async def _release_after_exit(child: asyncio.subprocess.Process, job) -> None:
    # Process.wait() may wait for pipes held by descendants of the launcher.
    while child.returncode is None and _jobs.get(child.pid) is job:
        await asyncio.sleep(0.1)
    if _jobs.get(child.pid) is job:
        release(child.pid)


def release(pid: int) -> None:
    """Close a Windows job and terminate any remaining descendants."""
    _workspaces.pop(pid, None)
    job = _jobs.pop(pid, None)
    if job is not None:
        job.Close()


def group_alive(pid: int) -> bool:
    if os.name == "nt":
        job = _jobs.get(pid)
        return job is not None and bool(
            win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)["ActiveProcesses"]
        )
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def signal_group(pid: int, *, force: bool) -> None:
    if os.name == "nt":
        job = _jobs.get(pid)
        if job is not None:
            win32job.TerminateJobObject(job, 1)
        return

    try:
        os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
    except ProcessLookupError:
        pass


def windows_start_time(pid: int) -> str | None:
    # PROCESS_QUERY_LIMITED_INFORMATION works for ordinary users' own processes.
    try:
        handle = win32api.OpenProcess(0x1000, False, pid)
        try:
            created = win32process.GetProcessTimes(handle)["CreationTime"]
        finally:
            handle.Close()
    except pywintypes.error:
        return None
    return f"windows:{created.isoformat()}"


def windows_workspace_pids(target: Path) -> list[int]:
    """Check this executor's live Job Objects before removing their workspaces."""
    root = target.resolve()
    return [pid for pid, cwd in tuple(_workspaces.items()) if cwd.is_relative_to(root) and group_alive(pid)]

