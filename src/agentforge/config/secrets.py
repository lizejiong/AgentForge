"""Validation for non-secret configuration and runtime credential references."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlsplit

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SENSITIVE = re.compile(
    r"secret|token|password|passwd|(^|[_-])pass($|[_-])|cookie|api[_-]?key|private[_-]?key|credential|auth",
    re.IGNORECASE,
)
_URL = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s\"'<>]+")
_LITERAL = re.compile(
    r"(?i)\bbearer\s+\S+|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b(?:sk-(?:proj-|ant-api\d+-)?|gh[pousr]_|github_pat_|AIza|xox[baprs]-)[\w-]{12,}"
)


def sensitive_name(name: str) -> bool:
    return _SENSITIVE.search(name) is not None


def validate_env_var_name(name: str) -> str:
    if _ENV_NAME.fullmatch(name) is None:
        raise ValueError("Invalid environment variable name")
    return name


def reject_url_credentials(value: str, field_name: str = "URL") -> str:
    clean = value.strip()
    for match in _URL.finditer(clean):
        parsed = urlsplit(match.group())
        if parsed.username is not None or parsed.password is not None or any(
            sensitive_name(key) for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
        ):
            raise ValueError(f"{field_name} contains credentials")
    return clean


def reject_secret_literal(value: str, field_name: str = "configuration") -> str:
    if _LITERAL.search(value):
        raise ValueError(f"{field_name} contains a secret")
    return reject_url_credentials(value, field_name)


def reject_sensitive_kv(mapping: dict[str, str], field_name: str = "parameters") -> dict[str, str]:
    for key, value in mapping.items():
        if sensitive_name(key):
            raise ValueError(f"{field_name} cannot contain credential fields")
        reject_secret_literal(value, field_name)
    return mapping
