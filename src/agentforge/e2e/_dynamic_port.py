"""Process-safe loopback port leases and strict listener ownership checks."""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import psutil

from agentforge.kernel import file_lock
from agentforge.kernel.filesystem import atomic_text
from agentforge.kernel.lock import get_process_start_time

HOST = "127.0.0.1"


def runtime_identity() -> str:
    """Identify the process domain; never rely on a reused PID alone."""
    path = os.environ.get("AGENTFORGE_RUNTIME_ID_FILE")
    value = Path(path).read_text(encoding="ascii").strip() if path else os.environ.get("AGENTFORGE_RUNTIME_ID")
    if path and not value:
        raise ValueError("Managed E2E runtime identity is unavailable")
    return value or f"boot:{psutil.boot_time()}"


def available(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if os.name == "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                # Permit a previous known server's TIME_WAIT, not a live listener.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((HOST, port))
            sock.listen(1)
        return True
    except OSError:
        return False


@dataclass
class PortLease:
    port: int
    marker: Path
    identity: dict[str, str | int]
    clean: bool = False

    def confirm_clean(self) -> bool:
        """Release only after process cleanup and an actual bind/listen probe."""
        self.clean = available(self.port)
        if self.clean:
            self.marker.unlink(missing_ok=True)
        return self.clean


def _port_range() -> range:
    try:
        lo, hi = map(int, os.environ.get("AGENTFORGE_E2E_PORT_RANGE", "18000-18999").split("-"))
        if not 1024 <= lo <= hi <= 65535:
            raise ValueError
    except ValueError:
        raise ValueError("Invalid AGENTFORGE_E2E_PORT_RANGE") from None
    return range(lo, hi + 1)


@contextmanager
def lease_port(root: Path, requirement_id: str, e2e_run_id: str) -> Iterator[PortLease]:
    reserved = {8765, int(os.environ.get("AGENTFORGE_PORT", "8765")),
                int(os.environ.get("AGENTFORGE_LISTEN_PORT", "8765"))}
    root.mkdir(parents=True, exist_ok=True)
    for port in _port_range():
        if port in reserved:
            continue
        fd = os.open(root / f"{port}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                file_lock.acquire(fd)
            except BlockingIOError:
                continue
            marker = root / f"{port}.lease.json"
            # A marker survives a crashed supervisor; absence of a live socket
            # alone is not proof that its server process cannot bind later.
            if marker.exists() or not available(port):
                continue
            identity = {"managed_port": port, "port_lease_id": uuid4().hex,
                        "requirement_id": requirement_id, "e2e_run_id": e2e_run_id,
                        "runtime_id": runtime_identity()}
            atomic_text(marker, json.dumps(identity))
            lease = PortLease(port, marker, identity)
            yield lease
            return
        finally:
            os.close(fd)
    raise RuntimeError("No available managed E2E port in configured range (active or cleanup pending)")


def reconcile_port(root: Path, pid_info: dict) -> bool:
    """Recovery may release a marker only after verifying the exact lease identity."""
    port = pid_info.get("managed_port")
    if type(port) is not int or not 1024 <= port <= 65535:
        return False
    if pid_info.get("runtime_id") != runtime_identity():
        return False
    marker = root / f"{port}.lease.json"
    fd = os.open(root / f"{port}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            file_lock.acquire(fd)
        except BlockingIOError:
            return False
        if not marker.is_file():
            return available(port)
        existing = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(existing, dict) or not all(
            key in existing and existing[key] == pid_info.get(key)
            for key in ("managed_port", "port_lease_id", "requirement_id", "e2e_run_id", "runtime_id")
        ):
            return False
        if not available(port):
            return False
        marker.unlink()
        return True
    except (OSError, ValueError):
        return False
    finally:
        os.close(fd)


def substitute(value: str, port: int) -> str:
    return value.replace("{AF_E2E_HOST}", HOST).replace("{AF_E2E_PORT}", str(port))


def managed_url(value: str, port: int) -> str:
    if "{AF_E2E_PORT}" not in value:
        raise ValueError("Managed auto port URL requires {AF_E2E_PORT}")
    url = substitute(value, port)
    parsed = urlsplit(url)
    if (parsed.scheme != "http" or parsed.hostname != HOST or parsed.port != port
            or parsed.username is not None or parsed.password is not None or parsed.fragment):
        raise ValueError("Managed auto port URLs must target the assigned loopback endpoint")
    return url


def expand(config, port: int):
    env = dict(config.env_overrides)
    login = env.get("E2E_LOGIN_URL")
    if login and ("{AF_E2E_PORT}" in login or "{AF_E2E_HOST}" in login):
        env["E2E_LOGIN_URL"] = managed_url(login, port)
    env.update(AF_E2E_PORT=str(port), AF_E2E_HOST=HOST)
    return config.model_copy(update={
        "base_url": managed_url(config.base_url, port),
        "dev_server_ready_url": managed_url(config.dev_server_ready_url or config.base_url, port),
        "dev_server_command": [substitute(arg, port) for arg in config.dev_server_command or []],
        "dev_server_env": {
            **{key: substitute(value, port) for key, value in config.dev_server_env.items()},
            "AF_E2E_PORT": str(port), "AF_E2E_HOST": HOST,
        },
        "env_overrides": env,
    })


def listener_identity(pid: int, start: str | None, port: int) -> tuple[int, str] | None:
    if not start or get_process_start_time(pid) != start:
        return None
    try:
        parent = psutil.Process(pid)
        owners = []
        # Enumerate OS listeners, not just descendants: a foreign process
        # sharing the endpoint must invalidate ownership as well.
        listeners = [conn for conn in psutil.net_connections(kind="tcp")
                     if conn.status == psutil.CONN_LISTEN and conn.laddr.port == port]
        tree = {p.pid for p in [parent, *parent.children(recursive=True)]}
        for conn in listeners:
            if conn.pid not in tree or conn.laddr.ip != HOST:
                return None
            if os.name != "nt" and os.getpgid(conn.pid) != pid:
                return None
            owner_start = get_process_start_time(conn.pid)
            if not owner_start:
                return None
            owners.append((conn.pid, owner_start))
        if get_process_start_time(pid) != start or len(set(owners)) != 1:
            return None
        return owners[0]
    except (psutil.Error, OSError):
        return None


def owns_listener(pid: int, start: str | None, port: int) -> bool:
    return listener_identity(pid, start, port) is not None
