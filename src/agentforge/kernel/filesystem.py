"""Filesystem operations shared by Windows and POSIX workloads."""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import time
from collections.abc import Callable
from pathlib import Path


def _retry_windows_sharing(operation: Callable[[], None]) -> None:
    deadline = time.monotonic() + 2.0
    while True:
        try:
            operation()
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (32, 33) or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def atomic_text(path: Path, text: str) -> None:
    """Replace a file after closing a same-directory temporary file."""
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(text)
        _retry_windows_sharing(lambda: os.replace(temp_path, path))
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def remove_tree(path: Path) -> None:
    """Remove a managed tree, preserving the targets of directory links."""
    if path.is_junction():
        path.rmdir()
        return
    if path.is_symlink():
        path.unlink()
        return
    if not path.exists():
        return

    def repair_read_only(operation, name: str, exc: BaseException) -> None:
        target = Path(name)
        if os.name != "nt" or not isinstance(exc, PermissionError) or target.is_symlink() or target.is_junction():
            raise exc
        info = target.lstat()
        if not info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
            raise exc
        target.chmod(info.st_mode | stat.S_IWRITE)
        operation(name)

    _retry_windows_sharing(lambda: shutil.rmtree(path, onexc=repair_read_only))
