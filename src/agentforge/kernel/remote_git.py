"""Restricted Git network transport for operator-authorized remote repositories."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit

from agentforge.kernel import file_lock, process
from agentforge.kernel.storage import require_storage


def canonical_remote(value: str, *, require_allowed: bool = True) -> str:
    if not isinstance(value, str) or any(char.isspace() or ord(char) < 32 for char in value):
        raise ValueError("Invalid Git remote URL")
    scp = re.fullmatch(r"git@([A-Za-z0-9.-]+):([A-Za-z0-9._/-]+)", value)
    if scp:
        value = f"ssh://git@{scp[1]}/{scp[2]}"
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise ValueError("Invalid Git remote URL") from None
    if (
        url.scheme not in {"https", "ssh"} or not url.hostname
        or not re.fullmatch(r"[A-Za-z0-9.-]+", url.hostname)
        or url.password is not None or url.query or url.fragment or port == 0
        or (url.scheme == "https" and url.username is not None)
        or (url.scheme == "ssh" and url.username != "git")
        or not re.fullmatch(r"/[A-Za-z0-9._/-]+", url.path)
        or any(part in {"", ".", ".."} for part in url.path[1:].split("/"))
    ):
        raise ValueError("Only credential-free HTTPS and git SSH remotes are permitted")
    host = url.hostname.lower()
    default_port = 443 if url.scheme == "https" else 22
    effective_port = port or default_port
    allowed = {item.strip().lower() for item in os.environ.get("AGENTFORGE_GIT_ALLOWED_HOSTS", "").split(",") if item.strip()}
    if require_allowed and (
        f"{host}:{effective_port}" not in allowed
        and not (host in allowed and effective_port == default_port)
    ):
        raise ValueError("Remote Git host/port is not in AGENTFORGE_GIT_ALLOWED_HOSTS")
    return f"{url.scheme}://{'git@' if url.scheme == 'ssh' else ''}{host}{':' + str(port) if port and port != default_port else ''}{url.path}"


def branch_ref(branch: str) -> str:
    branch = branch.strip()
    if (
        not branch or branch.startswith(("-", "/")) or branch.endswith(("/", "."))
        or ".." in branch or "@{" in branch or "//" in branch
        or not re.fullmatch(r"[A-Za-z0-9_./-]+", branch)
        or any(p.startswith(".") or p.endswith(".lock") for p in branch.split("/"))
    ):
        raise ValueError("Invalid Git branch name")
    return branch


class RepositoryBusyError(ValueError):
    """A mutually exclusive repository operation currently owns the lock."""


@contextmanager
def repository_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            file_lock.acquire(fd)
        except BlockingIOError:
            raise RepositoryBusyError("Repository operation already in progress; retry after completion") from None
        yield
    finally:
        os.close(fd)


def _environment(*, github_auth: bool = False) -> dict[str, str]:
    names = {"PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL",
             "SSH_AUTH_SOCK", "SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO", "GH_CONFIG_DIR", "XDG_CONFIG_HOME"}
    if github_auth:
        names.add("GH_TOKEN")
    env = {key: val for key, val in os.environ.items() if key.upper() in names}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1", "GIT_LFS_SKIP_SMUDGE": "1", "GCM_INTERACTIVE": "Never", "GH_PROMPT_DISABLED": "1",
        "GIT_SSH_COMMAND": f"ssh -F {os.devnull} -o BatchMode=yes -o StrictHostKeyChecking=yes -o ProxyCommand=none -o ProxyJump=none",
    })
    return env


async def _run(argv: list[str], cwd: Path, timeout: int, github_auth: bool) -> str:
    proc = await process.spawn(*argv, cwd=str(cwd), env=_environment(github_auth=github_auth),
                               stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        if proc.returncode:
            raise ValueError("Git operation failed; check remote, branch, credentials and connectivity")
        return out.decode("utf-8", "strict").strip()
    except (TimeoutError, asyncio.CancelledError):
        process.signal_group(proc.pid, force=True)
        await proc.communicate()
        raise
    finally:
        process.release(proc.pid)


def execute(argv: list[str], cwd: Path, timeout: int = 120, *, github_auth: bool = False) -> str:
    try:
        return asyncio.run(_run(argv, cwd, timeout, github_auth))
    except TimeoutError:
        raise ValueError("Git operation timed out") from None


def git(cwd: Path, *args: str, github_auth: bool = False) -> str:
    flags = ["-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
             "-c", "protocol.ssh.allow=always", "-c", "http.followRedirects=false", "-c", "http.sslVerify=true",
             "-c", "push.followTags=false", "-c", "push.recurseSubmodules=no",
             "-c", "core.hooksPath=" + os.devnull, "-c", "credential.helper=",
             "-c", "submodule.recurse=false", "-c", "fetch.recurseSubmodules=false"]
    # This helper is an administrator-installed executable, never a URL-supplied command.
    if github_auth and shutil.which("gh"):
        flags.extend(["-c", "credential.https://github.com.helper=!gh auth git-credential"])
    return execute(["git", *flags, *args], cwd, github_auth=github_auth)


def validate_checkout(path: Path, remote: str, *, require_allowed: bool = True) -> None:
    remote = canonical_remote(remote, require_allowed=require_allowed)
    if require_allowed:
        dotgit = path / ".git"
        config_file = dotgit / "config"
        if (path.resolve() != path or not dotgit.is_dir() or dotgit.is_symlink()
                or dotgit.is_junction() or not config_file.is_file() or config_file.is_symlink()
                or (dotgit / "commondir").exists() or (dotgit / "config.worktree").exists()):
            raise ValueError("Managed Git directory identity changed")
        config = git(Path(path.anchor), "config", "--file", str(config_file), "--no-includes", "--null", "--list")
    else:
        config = git(path, "config", "--local", "--no-includes", "--null", "--list")
    urls = []
    for row in config.split("\0"):
        name, _, value = row.partition("\n")
        name = name.lower()
        if name == "remote.origin.url":
            urls.append(value)
        if (name.startswith(("url.", "include.", "includeif.", "credential.", "http.", "filter.", "push.", "submodule."))
                or name in {"core.worktree", "core.sshcommand", "core.gitproxy", "core.hookspath",
                            "core.alternaterefscommand", "core.fsmonitor", "extensions.worktreeconfig"}
                or (name.startswith("remote.") and not name.endswith((".url", ".fetch"))
                    and not (name == "remote.origin.tagopt" and value == "--no-tags"))):
            raise ValueError("Repository has an unsafe local transport override")
    if len(urls) != 1 or canonical_remote(urls[0], require_allowed=require_allowed) != remote:
        raise ValueError("Managed repository origin identity changed")


def github_https(remote: str) -> bool:
    url = urlsplit(remote)
    return url.scheme == "https" and url.hostname == "github.com" and url.port in (None, 443)


def clone(remote: str, branch: str, target: Path) -> None:
    remote = canonical_remote(remote)
    branch = branch_ref(branch)
    require_storage(target.parent)
    git(Path(target.anchor), "clone", "--branch", branch, "--no-tags", "--", remote, str(target), github_auth=github_https(remote))
    validate_checkout(target, remote)


def fetch(path: Path, remote: str, branch: str) -> str:
    remote = canonical_remote(remote)
    branch = branch_ref(branch)
    require_storage(path)
    validate_checkout(path, remote)
    ref = f"refs/remotes/origin/{branch}"
    git(path, "fetch", "--no-tags", "--", remote, f"+refs/heads/{branch}:{ref}", github_auth=github_https(remote))
    return git(path, "rev-parse", "--verify", ref + "^{commit}")


def branches(path: Path, remote: str) -> dict[str, str]:
    remote = canonical_remote(remote)
    validate_checkout(path, remote)
    rows = git(path, "ls-remote", "--heads", "--", remote, github_auth=github_https(remote))
    return {ref.removeprefix("refs/heads/"): sha for line in rows.splitlines()
            for sha, ref in [line.split("\t", 1)]}


def pin(path: Path, requirement_id: str, name: str, sha: str) -> None:
    ref = _pin_ref(requirement_id, name, sha)
    git(path, "update-ref", ref, sha, "0" * len(sha))


def push(path: Path, remote: str, sha: str, source: str, target: str, *, managed: bool = True) -> None:
    remote = canonical_remote(remote, require_allowed=managed)
    source, target = branch_ref(source), branch_ref(target)
    if source == target or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise ValueError("Refusing to push an unverified commit or the target branch")
    validate_checkout(path, remote, require_allowed=managed)
    git(path, "push", "--", remote, f"{sha}:refs/heads/{source}", github_auth=github_https(remote))

def remote_head(path: Path, remote: str, branch: str, *, managed: bool = True) -> str | None:
    remote = canonical_remote(remote, require_allowed=managed)
    ref = f"refs/heads/{branch_ref(branch)}"
    validate_checkout(path, remote, require_allowed=managed)
    rows = git(path, "ls-remote", "--heads", "--", remote, ref, github_auth=github_https(remote))
    if not rows:
        return None
    parts = rows.split("\t")
    if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", parts[0]) or parts[1] != ref:
        raise ValueError("Remote branch identity could not be confirmed")
    return parts[0]


def unpin(path: Path, requirement_id: str, name: str, sha: str) -> None:
    git(path, "update-ref", "-d", _pin_ref(requirement_id, name, sha), sha)


def _pin_ref(requirement_id: str, name: str, sha: str) -> str:
    if (not re.fullmatch(r"[A-Za-z0-9_-]+", requirement_id) or name not in {"base", "target"}
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha)):
        raise ValueError("Invalid immutable pin identity")
    return f"refs/agentforge/pins/{requirement_id}/{name}"
