"""Fail closed on secret-bearing payloads and destructive SQL migration statements."""

from __future__ import annotations

import re
from typing import Any

from agentforge.config.secrets import reject_secret_literal, sensitive_name
from agentforge.contracts.external import ExternalChange, StaticCheck

_SQL_DANGEROUS = re.compile(
    r"\b(?:DROP|TRUNCATE|GRANT|REVOKE|EXEC(?:UTE)?|COPY|ATTACH|DETACH|"
    r"DELETE|PURGE|KILL|MERGE|USE|DO)\b|\bALTER\s+(?:SYSTEM|ROLE|USER)\b", re.IGNORECASE,
)


def _check_secrets(payload: Any) -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            if sensitive_name(key):
                raise ValueError("Sensitive keys require runtime credentials")
            _check_secrets(value)
    elif isinstance(payload, list):
        for value in payload:
            _check_secrets(value)
    elif isinstance(payload, str):
        reject_secret_literal(payload, "change payload")


def static_checks(change: ExternalChange, payload: Any) -> list[StaticCheck]:
    checks = []
    try:
        _check_secrets(payload)
        reject_secret_literal(change.summary, "change summary")
    except ValueError:
        checks.append(StaticCheck(
            rule_id="NO_CREDENTIALS", passed=False, severity="blocker",
            message="External changes cannot contain credentials",
        ))
    if change.change_type == "sql_migration" and (
        not isinstance(payload, str) or not payload.strip() or _SQL_DANGEROUS.search(payload)
    ):
        checks.append(StaticCheck(
            rule_id="NON_DESTRUCTIVE_SQL", passed=False, severity="blocker",
            message="SQL migration contains an unsupported or destructive statement",
        ))
    return checks
