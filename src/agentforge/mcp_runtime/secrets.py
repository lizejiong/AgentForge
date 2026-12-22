"""Runtime credentials stay with the trusted parent and its provider processes."""

from __future__ import annotations

import os
from collections.abc import Mapping

from agentforge.config.external import HEADER_REF, CredentialScope, McpProviderConfig
from agentforge.config.secrets import sensitive_name
from agentforge.kernel.redactor import Redactor
from agentforge.mcp_runtime.protocol import McpOperationError

_OS_NAMES = frozenset("""
    SYSTEMROOT SYSTEMDRIVE COMSPEC WINDIR PATH PATHEXT TEMP TMP TMPDIR USERPROFILE
    APPDATA LOCALAPPDATA HOMEDRIVE HOMEPATH HOME USER LOGNAME LANG LC_ALL LC_CTYPE TERM
    PYTHONUTF8 SSL_CERT_FILE SSL_CERT_DIR NODE_EXTRA_CA_CERTS HTTP_PROXY HTTPS_PROXY NO_PROXY
""".split())

_CLI_NAMES = {
    "claude-code": {"ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"},
    "codex": {"OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY", "CODEX_HOME"},
    "agy": {"GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_CLI_HOME"},
}


class SecretBroker:
    def __init__(
        self, providers: Mapping[str, McpProviderConfig], environ: Mapping[str, str] | None = None
    ) -> None:
        self.environ = os.environ if environ is None else environ
        self.excluded = frozenset(
            name.upper() for provider in providers.values()
            for binding in provider.credentials.values() for name in binding.env_vars
        )

    def base_env(self) -> dict[str, str]:
        return {
            key: value for key, value in self.environ.items()
            if key.upper() in _OS_NAMES and key.upper() not in self.excluded and not value.startswith("()")
        }

    def build_agent_env(
        self, cli: str, allowlist: list[str], overrides: Mapping[str, str]
    ) -> dict[str, str]:
        env = self.base_env()
        explicit = set(allowlist)
        auth = _CLI_NAMES.get(cli, set())
        for key, value in self.environ.items():
            if key.upper() in self.excluded:
                continue
            if key.upper() in auth or (key in explicit and not sensitive_name(key)):
                env[key] = value
        env.update({
            key: value for key, value in overrides.items()
            if key.upper() not in self.excluded
        })
        return env

    def redactor(self) -> Redactor:
        return Redactor([value for key, value in self.environ.items() if key.upper() in self.excluded and value])

    def resolve(
        self,
        provider: McpProviderConfig,
        scope: CredentialScope,
        ephemeral: Mapping[str, str] | None = None,
    ) -> tuple[dict[str, str], dict[str, str], Redactor]:
        binding = provider.credentials.get(scope)
        env = self.base_env()
        secret_names = set(binding.env_vars) if binding else set()
        if ephemeral and (not binding or not binding.allow_ephemeral_prompt or set(ephemeral) - secret_names):
            raise McpOperationError("ERR_UNAUTHORIZED", "Temporary credentials are not authorized")
        secrets = {
            name: (ephemeral or {}).get(name) or self.environ.get(name)
            for name in secret_names
        }
        if any(not value or "\n" in value or "\r" in value for value in secrets.values()):
            raise McpOperationError("ERR_UNAUTHORIZED", f"Missing or invalid credential for {scope}")
        env.update(secrets)
        headers = {
            name: HEADER_REF.sub(lambda match: secrets[match[1]], template)
            for name, template in (binding.http_headers.items() if binding else ())
        }
        known = [value for key, value in self.environ.items() if key.upper() in self.excluded and value]
        known.extend(value for value in secrets.values() if value)
        return env, headers, Redactor(known)
