"""Error signature extraction and consecutive duplicate error detection."""

from __future__ import annotations

import hashlib
import re

_TIMESTAMP_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_ABS_WORKTREE_RE = re.compile(r"/[^\s:]+/\.agentforge/worktrees/[^\s/]+/[^\s/]+/")
_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|seconds)\b", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


def compute_error_signature(error_text: str, category: str = "") -> str:
    """Normalize an error message and return a stable SHA-256 prefix signature.

    Strips volatile details (timestamps, hex memory addresses, UUIDs, worktree paths, durations)
    so identical root failures across retries produce the exact same signature.
    """
    normalized = error_text.strip()
    # Keep the most salient lines (last 10 non-empty lines or lines with error markers)
    lines = [line.strip() for line in normalized.splitlines() if line.strip()]
    salient = [
        line
        for line in lines
        if any(tok in line.lower() for tok in ("error", "fail", "assert", "exception", "traceback", "denied", "missing", "conflict"))
    ]
    selected = salient[-8:] if salient else lines[-8:]
    body = "\n".join(selected)
    body = _TIMESTAMP_RE.sub("<TS>", body)
    body = _HEX_RE.sub("<HEX>", body)
    body = _UUID_RE.sub("<UUID>", body)
    body = _ABS_WORKTREE_RE.sub("<WORKTREE>/", body)
    body = _DURATION_RE.sub("<DUR>", body)
    body = _WS_RE.sub(" ", body).strip().lower()
    raw = f"{category.lower()}|{body}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def update_error_repeat(
    previous_sig: str | None,
    previous_count: int,
    new_sig: str,
    threshold: int = 2,
) -> tuple[int, bool]:
    """Return (new_count, tripped) for consecutive identical error signature circuit breaking."""
    if previous_sig == new_sig:
        count = previous_count + 1
    else:
        count = 1
    return count, count >= threshold
