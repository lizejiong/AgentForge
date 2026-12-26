"""Small disk admission guard; never delete user data."""
from __future__ import annotations

import os
import shutil
from pathlib import Path


class LowStorageError(ValueError):
    """Insufficient (or unverifiable) storage for a new write-heavy operation."""


def storage_status(path: Path) -> dict[str, int | bool]:
    minimum = int(os.environ.get("AGENTFORGE_MIN_FREE_BYTES", str(2 * 1024**3)))
    if minimum < 0:
        raise ValueError("AGENTFORGE_MIN_FREE_BYTES must be non-negative")
    existing = path.expanduser().absolute()
    while not existing.exists():
        if existing == existing.parent:
            raise LowStorageError("Cannot resolve storage location")
        existing = existing.parent
    try:
        free = shutil.disk_usage(existing).free
    except OSError as exc:
        raise LowStorageError("Cannot determine available disk space") from exc
    return {"free_bytes": free, "minimum_free_bytes": minimum, "ready": free >= minimum}


def require_storage(path: Path) -> None:
    if not storage_status(path)["ready"]:
        raise LowStorageError("Insufficient free disk space; free space before starting a new operation")
