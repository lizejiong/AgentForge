"""Unified secret redactor for logs, event streams, and report excerpts."""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"

# High-confidence secret patterns for redaction across logs, events, and reports.
_SECRET_PATTERNS: list[re.Pattern[str]] = [
    # OpenAI / Anthropic / Stripe / GitHub / Slack / AWS / Google tokens
    re.compile(r"\bsk-(?:proj-|ant-api\d+-)?[A-Za-z0-9_\-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b"),
    # Bearer tokens & Authorization headers
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s\"']+"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{20,}"),
    # PEM private keys
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    # Generic env/config secret assignments: API_KEY=..., SECRET=..., PASSWORD=..., TOKEN=...
    re.compile(
        r"(?i)((?:api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|private[_-]?key|password|passwd|client[_-]?secret)\s*[:=]\s*[\"']?)([A-Za-z0-9+/=_\-.]{12,})([\"']?)"
    ),
]


class Redactor:
    """Redacts known secrets and sensitive tokens with [REDACTED]."""

    def __init__(self, extra_secrets: list[str] | None = None) -> None:
        self._extra_secrets = sorted({s for s in (extra_secrets or []) if s}, key=len, reverse=True)

    def redact_text(self, text: str) -> str:
        if not text:
            return text
        result = text
        for literal in self._extra_secrets:
            result = result.replace(literal, REDACTED)

        for pattern in _SECRET_PATTERNS:
            if pattern.groups == 3:
                result = pattern.sub(rf"\1{REDACTED}\3", result)
            elif pattern.groups == 1:
                result = pattern.sub(rf"\1{REDACTED}", result)
            else:
                result = pattern.sub(REDACTED, result)
        return result

    def redact_obj(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.redact_text(obj)
        if isinstance(obj, list):
            return [self.redact_obj(item) for item in obj]
        if isinstance(obj, dict):
            return {k: self.redact_obj(v) for k, v in obj.items()}
        return obj


DEFAULT_REDACTOR = Redactor()


def redact_text(text: str) -> str:
    return DEFAULT_REDACTOR.redact_text(text)


def redact_obj(obj: Any) -> Any:
    return DEFAULT_REDACTOR.redact_obj(obj)


def truncate_excerpt(text: str, max_bytes: int = 4096) -> str:
    """Redact and truncate text to at most max_bytes UTF-8 bytes."""
    cleaned = redact_text(text)
    encoded = cleaned.encode("utf-8")
    if len(encoded) <= max_bytes:
        return cleaned
    suffix = "\n...[truncated]..."
    budget = max(0, max_bytes - len(suffix.encode("utf-8")))
    truncated = encoded[:budget].decode("utf-8", errors="ignore")
    return truncated + suffix
