"""Pluggable execution sandbox backend (Noop / Bubblewrap) and command env sanitization."""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from agentforge.config.loader import without_provider_credentials

SandboxBackendName = Literal["off", "auto", "bwrap"]
SandboxNetworkMode = Literal["none", "host"]

_SAFE_COMMAND_ENV_KEYS: frozenset[str] = frozenset(
    """
    PATH HOME USER LOGNAME LANG LC_ALL LC_CTYPE TZ TERM SHELL TMPDIR TEMP TMP
    SYSTEMROOT SYSTEMDRIVE COMSPEC WINDIR PATHEXT USERPROFILE APPDATA LOCALAPPDATA
    HOMEDRIVE HOMEPATH PYTHONUTF8 PYTHONPATH VIRTUAL_ENV UV_CACHE_DIR PIP_CACHE_DIR
    PIP_INDEX_URL PIP_EXTRA_INDEX_URL PIP_TRUSTED_HOST NODE_ENV NODE_EXTRA_CA_CERTS
    NPM_CONFIG_REGISTRY NPM_CONFIG_CACHE PNPM_HOME COREPACK_HOME GOPATH GOMODCACHE
    GOCACHE CARGO_HOME RUSTUP_HOME JAVA_HOME M2_HOME GRADLE_USER_HOME SSL_CERT_FILE
    SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE HTTP_PROXY HTTPS_PROXY NO_PROXY
    PLAYWRIGHT_BROWSERS_PATH CI FORCE_COLOR NO_COLOR GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL
    GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL GIT_TERMINAL_PROMPT GH_PROMPT_DISABLED
    """.split()
)

_SENSITIVE_ENV_RE = re.compile(
    r"(SECRET|TOKEN|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|CREDENTIAL|COOKIE|AUTH)",
    re.IGNORECASE,
)

_EXPLICITLY_STRIPPED_KEYS: frozenset[str] = frozenset(
    """
    ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN CLAUDE_CODE_OAUTH_TOKEN
    OPENAI_API_KEY CODEX_API_KEY GEMINI_API_KEY GOOGLE_API_KEY
    GH_TOKEN GITHUB_TOKEN GITHUB_ENTERPRISE_TOKEN GH_ENTERPRISE_TOKEN
    AGENTFORGE_USERS AGENTFORGE_ACCESS_PASSWORD AGENTFORGE_SESSION_SECRET
    """.split()
)


class SandboxUnavailableError(RuntimeError):
    """Raised when an explicitly requested sandbox backend cannot run (fail-closed)."""


@dataclass(frozen=True)
class SandboxSpec:
    """Least-privilege filesystem, PID, and network boundary for a child process."""

    workspace: Path
    workspace_writable: bool = True
    writable_paths: tuple[Path, ...] = ()
    readonly_paths: tuple[Path, ...] = ()
    hidden_paths: tuple[Path, ...] = ()
    network_mode: SandboxNetworkMode = "none"
    isolate_pid: bool = True


class SandboxBackend(Protocol):
    """Pluggable execution sandbox backend (Noop / Bwrap now; Docker in Phase 3)."""

    name: str

    def probe(self) -> tuple[bool, str]: ...

    def wrap_command(self, argv: list[str], spec: SandboxSpec) -> list[str]: ...


def build_sanitized_command_env(
    environ: Mapping[str, str] | None = None,
    env_extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a strict whitelist environment for untrusted repository commands."""
    source = os.environ if environ is None else environ
    filtered = without_provider_credentials(dict(source))
    out: dict[str, str] = {}
    for key, value in filtered.items():
        upper = key.upper()
        if upper in _EXPLICITLY_STRIPPED_KEYS or _SENSITIVE_ENV_RE.search(key):
            continue
        if upper in _SAFE_COMMAND_ENV_KEYS:
            out[key] = value
    if env_extra:
        out.update(without_provider_credentials(dict(env_extra)))
    return out


def apply_sandbox_cache_env(env: dict[str, str]) -> dict[str, str]:
    """Point common package/build caches to writable /tmp inside bwrap (where $HOME is read-only)."""
    env.setdefault("XDG_CACHE_HOME", "/tmp/.cache")
    env.setdefault("NPM_CONFIG_CACHE", "/tmp/.npm")
    env.setdefault("PIP_CACHE_DIR", "/tmp/.pip-cache")
    env.setdefault("UV_CACHE_DIR", "/tmp/.uv-cache")
    env.setdefault("GOCACHE", "/tmp/.go-cache")
    return env


def _hub_root() -> Path:
    raw = os.environ.get("AGENTFORGE_HUB")
    return Path(raw).expanduser().resolve() if raw else (Path.home() / ".agentforge" / "hub").resolve()


def _repo_root_boundary() -> Path | None:
    raw = os.environ.get("AGENTFORGE_REPO_ROOT")
    return Path(raw).expanduser().resolve() if raw else None


def _discover_repo_root(workspace: Path) -> Path | None:
    """Locate enclosing repository root and linked worktree git dir if workspace is inside a repo."""
    resolved = workspace.resolve()
    dot_git = resolved / ".git"
    if dot_git.is_dir():
        return resolved
    if dot_git.is_file():
        try:
            line = dot_git.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
        except (OSError, IndexError):
            return None
        if line.startswith("gitdir:"):
            raw_gitdir = line.split(":", 1)[1].strip()
            gitdir = Path(raw_gitdir)
            if not gitdir.is_absolute():
                gitdir = (resolved / gitdir).resolve()
            # Linked worktree gitdir is <repo>/.git/worktrees/<name>
            if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                return gitdir.parent.parent.parent.resolve()
    return None


def _workspace_symlink_targets(workspace: Path) -> list[Path]:
    """Collect resolved targets of top-level symlinks in workspace (e.g. .venv, node_modules)."""
    targets: list[Path] = []
    if not workspace.is_dir():
        return targets
    try:
        for entry in workspace.iterdir():
            if entry.is_symlink():
                try:
                    target = entry.resolve(strict=True)
                except OSError:
                    continue
                if target != workspace and not target.is_relative_to(workspace):
                    targets.append(target)
    except OSError:
        pass
    return targets


def default_hidden_paths(
    *,
    allow_cli: str | None = None,
    workspace: Path | None = None,
) -> tuple[Path, ...]:
    """Return sensitive host paths masked inside the sandbox (hub, creds, sibling repos)."""
    home = Path.home().resolve()
    candidates: list[Path] = [
        _hub_root(),
        home / ".ssh",
        home / ".config" / "gh",
        home / ".git-credentials",
        home / ".netrc",
    ]
    cli_dirs: dict[str, list[Path]] = {
        "claude-code": [home / ".claude", home / ".claude.json"],
        "codex": [home / ".codex"],
        "agy": [home / ".gemini"],
    }
    for cli_name, paths in cli_dirs.items():
        if cli_name != allow_cli:
            candidates.extend(paths)

    repo_root = _discover_repo_root(workspace) if workspace is not None else None
    if repo_root is not None:
        candidates.append(repo_root / ".agentforge" / "state")

    managed_root = _repo_root_boundary()
    if managed_root is not None and managed_root.is_dir():
        candidates.append(managed_root)

    seen: set[Path] = set()
    result: list[Path] = []
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.exists():
            continue
        seen.add(resolved)
        result.append(resolved)
    return tuple(result)


def build_command_sandbox_spec(
    cwd: Path,
    *,
    writable_paths: Sequence[Path] = (),
    readonly_paths: Sequence[Path] = (),
    network_mode: SandboxNetworkMode | None = None,
) -> SandboxSpec:
    """Build a SandboxSpec for untrusted repository build/lint/test/bootstrap commands."""
    ws = cwd.resolve()
    env_net = os.environ.get("AGENTFORGE_SANDBOX_TEST_NET", "none").strip().lower()
    resolved_net: SandboxNetworkMode = (
        network_mode if network_mode is not None else ("host" if env_net == "host" else "none")
    )
    ro: list[Path] = list(readonly_paths)
    repo_root = _discover_repo_root(ws)
    if repo_root is not None and (repo_root / ".git").exists():
        ro.append((repo_root / ".git").resolve())
    ro.extend(_workspace_symlink_targets(ws))
    return SandboxSpec(
        workspace=ws,
        workspace_writable=True,
        writable_paths=tuple(p.resolve() for p in writable_paths),
        readonly_paths=tuple(dict.fromkeys(p.resolve() for p in ro)),
        hidden_paths=default_hidden_paths(allow_cli=None, workspace=ws),
        network_mode=resolved_net,
        isolate_pid=True,
    )


def build_agent_sandbox_spec(
    cli_name: str,
    workspace: Path,
    *,
    read_only: bool,
    tmp_dir: Path,
    readonly_paths: Sequence[Path] = (),
    writable_paths: Sequence[Path] = (),
) -> SandboxSpec:
    """Build a SandboxSpec for Coding Agent CLI processes (claude-code / agy)."""
    ws = workspace.resolve()
    home = Path.home().resolve()
    extra_rw: list[Path] = [tmp_dir.resolve(), *(p.resolve() for p in writable_paths)]
    if cli_name == "claude-code":
        cfg_dir = Path(os.environ["CLAUDE_CONFIG_DIR"]).expanduser().resolve() if os.environ.get("CLAUDE_CONFIG_DIR") else (home / ".claude")
        extra_rw.append(cfg_dir)
        claude_json = home / ".claude.json"
        if claude_json.exists():
            extra_rw.append(claude_json)
    elif cli_name == "agy":
        cfg_dir = Path(os.environ["GEMINI_CLI_HOME"]).expanduser().resolve() if os.environ.get("GEMINI_CLI_HOME") else (home / ".gemini")
        extra_rw.append(cfg_dir)

    ro: list[Path] = [p.resolve() for p in readonly_paths]
    repo_root = _discover_repo_root(ws)
    if repo_root is not None and (repo_root / ".git").exists():
        ro.append((repo_root / ".git").resolve())
    ro.extend(_workspace_symlink_targets(ws))

    return SandboxSpec(
        workspace=ws,
        workspace_writable=not read_only,
        writable_paths=tuple(dict.fromkeys(extra_rw)),
        readonly_paths=tuple(dict.fromkeys(ro)),
        hidden_paths=default_hidden_paths(allow_cli=cli_name, workspace=ws),
        network_mode="host",  # Agents need model API and local MCP bridge access
        isolate_pid=True,
    )


class NoopSandbox:
    """Passthrough backend when sandboxing is disabled."""

    name = "off"

    def __init__(self, detail: str = "sandbox disabled") -> None:
        self._detail = detail

    def probe(self) -> tuple[bool, str]:
        return True, self._detail

    def wrap_command(self, argv: list[str], spec: SandboxSpec) -> list[str]:
        return list(argv)


class BwrapSandbox:
    """Linux bubblewrap process sandbox (mount/PID/network namespaces, zero extra containers)."""

    name = "bwrap"

    def __init__(self, binary: str | None = None, *, mount_proc: bool = True) -> None:
        self._binary = binary or shutil.which("bwrap")
        self._mount_proc = mount_proc

    def probe_capabilities(self) -> tuple[bool, bool, str]:
        """Return (ok, mount_proc, detail); falls back to container-nested /proc inside Docker."""
        if sys.platform != "linux":
            return False, False, f"bubblewrap requires Linux (current platform: {sys.platform})"
        if not self._binary:
            return False, False, "bwrap binary not found on PATH"
        full_cmd = [
            self._binary,
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--unshare-pid", "--unshare-net", "--die-with-parent", "/bin/true",
        ]
        nested_cmd = [
            self._binary,
            "--ro-bind", "/", "/", "--dev", "/dev", "--tmpfs", "/tmp",
            "--unshare-net", "--die-with-parent", "/bin/true",
        ]
        first_err = ""
        for mount_proc, cmd in ((True, full_cmd), (False, nested_cmd)):
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
            except OSError as exc:
                return False, False, f"bwrap probe failed to launch: {exc}"
            except subprocess.TimeoutExpired:
                return False, False, "bwrap probe timed out"
            if res.returncode == 0:
                mode_label = "full" if mount_proc else "container-nested /proc"
                return True, mount_proc, f"bwrap ready ({self._binary}, {mode_label})"
            detail = (res.stderr or res.stdout).strip()[:240] or f"exit code {res.returncode}"
            if not first_err:
                first_err = detail
        hint = ""
        if "Failed to make / slave" in first_err or "Permission denied" in first_err:
            hint = (
                " (on Ubuntu/AppArmor Docker hosts, load docker/apparmor-agentforge via "
                "'sudo apparmor_parser -r -W docker/apparmor-agentforge' and set "
                "AGENTFORGE_APPARMOR_PROFILE=agentforge-sandbox)"
            )
        return False, False, f"bwrap probe failed: {first_err}{hint}"

    def probe(self) -> tuple[bool, str]:
        ok, _, detail = self.probe_capabilities()
        return ok, detail

    def wrap_command(self, argv: list[str], spec: SandboxSpec) -> list[str]:
        if not self._binary:
            raise SandboxUnavailableError("bwrap binary not found on PATH")
        ws = spec.workspace.resolve()
        cmd: list[str] = [self._binary, "--ro-bind", "/", "/", "--dev", "/dev"]
        if self._mount_proc:
            cmd.extend(["--proc", "/proc"])
        cmd.extend(["--tmpfs", "/tmp"])

        # Mask sensitive host directories/files before selectively re-exposing allowed paths.
        # Sort shallowest-first so nested mounts apply deterministically.
        for hidden in sorted(set(spec.hidden_paths), key=lambda p: len(p.parts)):
            if not hidden.exists():
                continue
            if hidden.is_dir():
                cmd.extend(["--tmpfs", str(hidden)])
            elif hidden.is_file():
                cmd.extend(["--ro-bind", "/dev/null", str(hidden)])

        # Expose explicit read-only paths (e.g. snapshots, images, repo .git, symlink targets).
        ro_paths = set(spec.readonly_paths)
        if argv:
            exe = Path(argv[0])
            if exe.is_absolute() and exe.exists():
                resolved_exe = exe.resolve()
                tmp_root = Path("/tmp").resolve()
                if resolved_exe.is_relative_to(tmp_root) and not resolved_exe.is_relative_to(ws):
                    ro_paths.add(resolved_exe)
        for ro_path in sorted(ro_paths, key=lambda p: len(p.parts)):
            if ro_path.exists():
                cmd.extend(["--ro-bind", str(ro_path), str(ro_path)])

        # Expose workspace with requested write/read-only mode.
        if ws.exists():
            flag = "--bind" if spec.workspace_writable else "--ro-bind"
            cmd.extend([flag, str(ws), str(ws)])

        # Expose explicit writable paths (e.g. junit temp dir, CLI config dir).
        for rw_path in sorted(set(spec.writable_paths), key=lambda p: len(p.parts)):
            if rw_path.exists():
                cmd.extend(["--bind", str(rw_path), str(rw_path)])

        if spec.isolate_pid and self._mount_proc:
            cmd.append("--unshare-pid")
        if spec.network_mode == "none":
            cmd.append("--unshare-net")
        cmd.extend(["--die-with-parent", "--chdir", str(ws), "--", *argv])
        return cmd


@functools.lru_cache(maxsize=8)
def _cached_bwrap_probe(binary: str | None) -> tuple[bool, bool, str]:
    return BwrapSandbox(binary).probe_capabilities()


def clear_sandbox_cache() -> None:
    """Reset cached probe results (primarily for tests)."""
    _cached_bwrap_probe.cache_clear()


def configured_sandbox_mode() -> SandboxBackendName:
    raw = os.environ.get("AGENTFORGE_SANDBOX_BACKEND")
    if raw is None or not raw.strip():
        deploy = os.environ.get("AGENTFORGE_DEPLOY_MODE", "local").strip().lower()
        return "bwrap" if deploy == "server" else "off"
    val = raw.strip().lower()
    if val in ("off", "none", "disabled"):
        return "off"
    if val == "bwrap":
        return "bwrap"
    if val == "auto":
        return "auto"
    raise SandboxUnavailableError(f"Unsupported AGENTFORGE_SANDBOX_BACKEND: {raw!r}")


def resolve_sandbox_backend(mode: SandboxBackendName | None = None) -> SandboxBackend:
    """Resolve active SandboxBackend; fail closed if 'bwrap' is explicitly requested."""
    effective = mode or configured_sandbox_mode()
    if effective == "off":
        return NoopSandbox("sandbox disabled (AGENTFORGE_SANDBOX_BACKEND=off)")
    binary = shutil.which("bwrap")
    ok, mount_proc, detail = _cached_bwrap_probe(binary)
    if ok:
        return BwrapSandbox(binary, mount_proc=mount_proc)
    if effective == "bwrap":
        raise SandboxUnavailableError(f"Sandbox backend 'bwrap' is required but unavailable: {detail}")
    return NoopSandbox(f"auto fallback to off: {detail}")


def diagnose_sandbox() -> dict[str, object]:
    """Return structured sandbox diagnostic info for `af doctor` and Web UI."""
    try:
        mode = configured_sandbox_mode()
    except SandboxUnavailableError as exc:
        return {
            "configured": os.environ.get("AGENTFORGE_SANDBOX_BACKEND", ""),
            "active_backend": "none",
            "ready": False,
            "detail": str(exc),
            "test_network_mode": os.environ.get("AGENTFORGE_SANDBOX_TEST_NET", "none"),
        }

    test_net = "host" if os.environ.get("AGENTFORGE_SANDBOX_TEST_NET", "none").strip().lower() == "host" else "none"
    if mode == "off":
        return {
            "configured": "off",
            "active_backend": "off",
            "ready": True,
            "detail": "沙箱已显式关闭（AGENTFORGE_SANDBOX_BACKEND=off）",
            "test_network_mode": test_net,
        }

    binary = shutil.which("bwrap")
    ok, _, detail = _cached_bwrap_probe(binary)
    if ok:
        return {
            "configured": mode,
            "active_backend": "bwrap",
            "ready": True,
            "detail": detail,
            "test_network_mode": test_net,
        }
    return {
        "configured": mode,
        "active_backend": "off",
        "ready": mode != "bwrap",
        "detail": detail,
        "test_network_mode": test_net,
    }
