"""Prepare repository snapshots for analysis, dependency inputs and testing."""

import shutil
import stat
import subprocess
import tarfile
import tempfile
from pathlib import Path

from agentforge.kernel.git_manager import GitError


def repository_root(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    result = subprocess.run(
        ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise GitError(f"Invalid Git repository at {resolved}: {result.stderr.strip()}")
    return Path(result.stdout.strip()).resolve()


def export_commit(repo_root: Path, commit: str, target: Path, *, read_only: bool = False) -> None:
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile() as archive:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "archive", "--format=tar", commit],
            stdout=archive,
            stderr=subprocess.PIPE,
        )
        if result.returncode:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise GitError(f"Cannot export {repo_root.name} at {commit}: {detail}")
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:") as tree:
            tree.extractall(target, filter="data")
    if read_only:
        for path in target.rglob("*"):
            if not path.is_symlink():
                path.chmod(path.stat().st_mode & ~0o222)
        target.chmod(target.stat().st_mode & ~0o222)


def make_writable_and_remove(path: Path) -> None:
    if not path.exists():
        return
    for item in [path, *sorted(path.rglob("*"), reverse=True)]:
        if not item.is_symlink():
            try:
                item.chmod(item.stat().st_mode | stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)
