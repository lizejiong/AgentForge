"""Select preinstalled, administrator-owned tools per execution, never per server."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

# Package managers precede the Node distribution's bundled shims.
_PROGRAMS = {
    "pnpm": ("pnpm",), "yarn": ("yarn",), "node": ("node", "npm"),
    "jdk": ("java", "javac"), "maven": ("mvn",), "gradle": ("gradle",),
}
_HOME = {"jdk": "JAVA_HOME", "maven": "MAVEN_HOME", "gradle": "GRADLE_HOME"}
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.+-]{0,63}")
_VERSION = re.compile(r"(?<![\w.])v?\d+\.\d+(?:[._+-][\w-]+)*")


@dataclass(frozen=True)
class _Tools:
    bins: tuple[str, ...]
    homes: dict[str, str]
    versions: dict[str, str]

    def apply(self, env: dict[str, str]) -> None:
        if self.bins:
            env["PATH"] = os.pathsep.join((*self.bins, env.get("PATH") or os.defpath))
            env.update(self.homes)


_current: ContextVar[_Tools | None] = ContextVar("agentforge_tools", default=None)


def _root() -> Path | None:
    raw = os.getenv("AGENTFORGE_TOOLCHAINS_ROOT")
    if not raw:
        return None
    root = Path(raw)
    if not root.is_absolute() or os.pathsep in raw:
        raise ValueError("AGENTFORGE_TOOLCHAINS_ROOT 必须为独立的绝对路径")
    return root.resolve()


def _layout(root: Path, kind: str, name: str) -> tuple[Path, dict[str, Path]]:
    if kind not in _PROGRAMS or not isinstance(name, str) or not _ID.fullmatch(name):
        raise ValueError("工具类型或版本标识无效")
    home = root / kind / name
    folder = home / "bin"
    if folder.resolve() != folder or not folder.is_dir():
        raise ValueError(f"未安装或目录无效：{kind}/{name}")
    commands = {}
    for program in _PROGRAMS[kind]:
        path = folder / (program + ".exe" if os.name == "nt" else program)
        if os.name == "nt" and program == "npm":
            path = folder / "node_modules" / "npm" / "bin" / "npm-cli.js"
        if not (path.is_file() and path.resolve().is_relative_to(home) and os.access(path, os.X_OK)):
            raise ValueError(f"工具缺失或入口无效：{kind}/{name} · {program}")
        commands[program] = path
    return home, commands


def inventory() -> dict[str, list[str]]:
    """List only complete installation layouts. Do not execute tools during listing."""
    result: dict[str, list[str]] = {kind: [] for kind in _PROGRAMS}
    root = _root()
    if root and root.is_dir():
        for kind in _PROGRAMS:
            directory = root / kind
            if not directory.is_dir() or directory.resolve() != directory:
                continue
            for entry in sorted(directory.iterdir()):
                try:
                    _layout(root, kind, entry.name)
                except (OSError, RuntimeError, ValueError):
                    continue
                result[kind].append(entry.name)
    return result


def _probe(program: str, path: Path, env: dict[str, str]) -> str:
    argv = [str(path), "-version" if program in ("java", "javac") else "--version"]
    if os.name == "nt" and program == "npm":
        argv.insert(0, str(path.parents[3] / "node.exe"))
    try:
        check = subprocess.run(
            argv, cwd=path.parent, env=env, timeout=10, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True,
        )
        with path.open("rb") as binary:
            digest = hashlib.file_digest(binary, "sha256").hexdigest()
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f"{program} 版本检查失败，请核对安装和依赖") from None
    output = check.stdout.decode("utf-8", errors="replace")
    if program == "gradle":
        output = next((line for line in output.splitlines() if line.startswith("Gradle ")), "")
    match = _VERSION.search(output)
    if not match:
        raise ValueError(f"无法确认 {program} 版本")
    return f"{program} {match[0]} sha256:{digest}"


def _resolve(selection: dict[str, str]) -> _Tools:
    if not selection:
        return _Tools((), {}, {})
    if not selection.keys() <= _PROGRAMS.keys():
        raise ValueError("未知的工具链类型")
    root = _root()
    if root is None:
        raise ValueError("请先由运维配置 AGENTFORGE_TOOLCHAINS_ROOT")
    layouts = {k: _layout(root, k, selection[k]) for k in _PROGRAMS if k in selection}
    homes = {_HOME[k]: str(home) for k, (home, _) in layouts.items() if k in _HOME}
    if "maven" in layouts:
        homes["M2_HOME"] = homes["MAVEN_HOME"]
    bins = tuple(str(home / "bin") for home, _ in layouts.values())
    versions: dict[str, str] = {}
    tools = _Tools(bins, homes, versions)
    # Probe the selected binaries from their trusted directories, outside the repository.
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TMP", "TEMP", "TMPDIR", "WINDIR",
    }}
    env.update(LC_ALL="C", NO_COLOR="1", COREPACK_ENABLE_NETWORK="0", NPM_CONFIG_OFFLINE="true")
    tools.apply(env)
    for kind, (_, commands) in layouts.items():
        signatures = []
        for program, path in commands.items():
            if os.name != "nt" and shutil.which(program, path=env["PATH"]) != str(path):
                raise ValueError(f"所选工具链存在重复的 {program} 入口")
            signatures.append(_probe(program, path, env))
        versions[kind] = " | ".join(signatures)
    return tools


def resolve_tools(selection: dict[str, str], *, env: dict[str, str] | None = None) -> dict[str, str]:
    """Return the version and launcher digest for every selected runtime."""
    tools = _resolve(selection)
    if env is not None:
        tools.apply(env)
    return tools.versions


@contextmanager
def _activate(tools: _Tools, versions: dict[str, str]) -> Iterator[None]:
    if tools.versions != versions:
        raise ValueError("工具链版本或入口发生变化，请恢复冻结版本或新建需求")
    token = _current.set(tools)
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def tool_scope(selection: dict[str, str], versions: dict[str, str]) -> Iterator[None]:
    with _activate(_resolve(selection), versions):
        yield


@asynccontextmanager
async def async_tool_scope(selection: dict[str, str], versions: dict[str, str]) -> AsyncIterator[None]:
    tools = await asyncio.to_thread(_resolve, selection) if selection else _resolve({})
    with _activate(tools, versions):
        yield


def apply_tools(env: dict[str, str]) -> None:
    """Modify only the child environment built by its caller."""
    if tools := _current.get():
        tools.apply(env)


def active_versions() -> dict[str, str]:
    tools = _current.get()
    return dict(tools.versions) if tools else {}
