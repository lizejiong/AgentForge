"""E2E worktree management and safe artifact resolution/listing helpers."""

from __future__ import annotations

import mimetypes
import os
import subprocess
from pathlib import Path

from agentforge.kernel.filesystem import remove_tree

_FORBIDDEN_ARTIFACT_NAMES = {"runner.lock", "runner.pid.json"}
_ARTIFACT_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".webm": "video/webm",
    ".mp4": "video/mp4",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
}


def create_e2e_worktree(repo_path: Path, worktree_path: Path, commit_sha: str) -> None:
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    if worktree_path.exists() or worktree_path.is_symlink() or worktree_path.is_junction():
        remove_e2e_worktree(repo_path, worktree_path)
    res = subprocess.run(
        ["git", "-C", str(repo_path), "worktree", "add", "--detach", str(worktree_path), commit_sha],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"无法为 E2E 运行创建隔离 Git worktree：{res.stderr.strip() or res.stdout.strip()}"
        )


def remove_e2e_worktree(repo_path: Path, worktree_path: Path) -> None:
    if worktree_path.resolve() == repo_path.resolve() and not (
        worktree_path.is_symlink() or worktree_path.is_junction()
    ):
        raise ValueError("Refusing to remove the repository checkout.")
    if os.name == "nt":
        remove_tree(worktree_path)
    subprocess.run(
        ["git", "-C", str(repo_path), "worktree", "remove", "--force", str(worktree_path)],
        capture_output=True,
        check=False,
    )
    if os.name != "nt":
        remove_tree(worktree_path)


def resolve_artifact_in_dir(report_dir: str, e2e_run_id: str, artifact_path: str) -> tuple[Path, str, str]:
    if not report_dir:
        raise KeyError(f"E2E run {e2e_run_id} has no report directory.")
    clean_rel = artifact_path.strip().lstrip("/")
    if not clean_rel or Path(clean_rel).is_absolute():
        raise ValueError("Invalid artifact path.")
    report_root = Path(report_dir).resolve()
    target = (report_root / clean_rel).resolve()
    if not target.is_relative_to(report_root) or target == report_root:
        raise ValueError("Artifact path escapes report directory.")
    if target.name in _FORBIDDEN_ARTIFACT_NAMES:
        raise ValueError(f"Access to internal runner file {target.name!r} is forbidden.")
    if not target.is_file():
        raise KeyError(f"Artifact not found: {clean_rel}")
    ext = target.suffix.lower()
    media_type = (
        _ARTIFACT_MEDIA_TYPES.get(ext)
        or mimetypes.guess_type(target.name)[0]
        or "application/octet-stream"
    )
    return target, media_type, target.name


def list_artifacts_in_dir(report_dir: str, *, limit: int = 200) -> list[dict]:
    if not report_dir:
        return []
    report_root = Path(report_dir).resolve()
    if not report_root.is_dir():
        return []
    items: list[dict] = []
    for entry in sorted(report_root.rglob("*")):
        if not entry.is_file():
            continue
        resolved = entry.resolve()
        if not resolved.is_relative_to(report_root):
            continue
        rel = resolved.relative_to(report_root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if resolved.name in _FORBIDDEN_ARTIFACT_NAMES:
            continue
        ext = resolved.suffix.lower()
        media_type = (
            _ARTIFACT_MEDIA_TYPES.get(ext)
            or mimetypes.guess_type(resolved.name)[0]
            or "application/octet-stream"
        )
        items.append(
            {
                "path": rel.as_posix(),
                "name": resolved.name,
                "size_bytes": resolved.stat().st_size,
                "media_type": media_type,
            }
        )
        if len(items) >= limit:
            break
    return items
