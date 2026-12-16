"""Project-level non-secret E2E configuration and runtime environment merging."""

from __future__ import annotations

import re
import urllib.parse
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_SENSITIVE_KEY_RE = re.compile(r"(SECRET|TOKEN|PASSWORD|PASS|COOKIE|API_KEY)", re.IGNORECASE)
_URL_CREDS_RE = re.compile(r"https?://[^:@/\s]+:[^@/\s]+@")


def _reject_url_credentials(value: str, field_name: str) -> str:
    clean = value.strip()
    if not clean:
        return ""
    if _URL_CREDS_RE.search(clean):
        raise ValueError(f"{field_name} 不得包含明文账号密码（user:pass@）。")
    parsed = urllib.parse.urlparse(clean)
    if parsed.username or parsed.password:
        raise ValueError(f"{field_name} 不得包含明文账号密码。")
    return clean


def _reject_sensitive_env(env_map: dict[str, str], field_name: str) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for raw_k, raw_v in env_map.items():
        key = raw_k.strip()
        if not key:
            continue
        if _SENSITIVE_KEY_RE.search(key):
            raise ValueError(
                f"{field_name} 禁止持久化敏感凭证键 {key!r}，请在单次运行时通过临时凭证字段传入。"
            )
        if _URL_CREDS_RE.search(raw_v):
            raise ValueError(f"{field_name}[{key!r}] 不得包含明文 URL 凭证。")
        cleaned[key] = raw_v
    return cleaned


class ProjectE2eConfig(BaseModel):
    """Project-level reusable E2E environment defaults (strictly non-secret)."""

    model_config = ConfigDict(extra="forbid")

    base_url: str = ""
    backend_url: str = ""
    frontend_service_mode: Literal["external", "managed"] = "external"
    dev_server_command: list[str] = Field(default_factory=list)
    dev_server_ready_url: str = ""
    dev_server_env: dict[str, str] = Field(default_factory=dict)
    auth_mode: Literal["none", "cookie", "password"] = "none"
    login_url: str = ""
    auth_user: str = ""
    openai_base_url: str = ""
    midscene_model_name: str = ""
    e2e_env: dict[str, str] = Field(default_factory=dict)

    @field_validator(
        "base_url",
        "backend_url",
        "dev_server_ready_url",
        "login_url",
        "openai_base_url",
    )
    @classmethod
    def _validate_urls(cls, v: str, info: object) -> str:
        field_name = getattr(info, "field_name", "url")
        return _reject_url_credentials(v, field_name)

    @field_validator("dev_server_env", "e2e_env")
    @classmethod
    def _validate_env_maps(cls, v: dict[str, str], info: object) -> dict[str, str]:
        field_name = getattr(info, "field_name", "env")
        return _reject_sensitive_env(v, field_name)

    @field_validator("dev_server_command")
    @classmethod
    def _clean_cmd(cls, v: list[str]) -> list[str]:
        return [part.strip() for part in v if part.strip()]

    @model_validator(mode="after")
    def _validate_managed(self) -> ProjectE2eConfig:
        if self.frontend_service_mode == "managed" and not self.dev_server_command:
            raise ValueError("项目级 E2E 配置选择 managed 模式时必须填写 dev_server_command。")
        return self


def resolve_e2e_execution_env(
    *,
    project_config: ProjectE2eConfig | None,
    base_url: str | None = None,
    backend_url: str | None = None,
    frontend_service_mode: Literal["external", "managed"] | None = None,
    dev_server_command: list[str] | None = None,
    dev_server_ready_url: str | None = None,
    dev_server_env: dict[str, str] | None = None,
    env_overrides: dict[str, str] | None = None,
    auth_mode: Literal["none", "cookie", "password"] | None = None,
    auth_cookie: str | None = None,
    login_url: str | None = None,
    auth_user: str | None = None,
    auth_pass: str | None = None,
    openai_api_key: str | None = None,
    openai_base_url: str | None = None,
    midscene_model_name: str | None = None,
) -> tuple[
    str,
    Literal["external", "managed"],
    list[str] | None,
    str | None,
    dict[str, str],
    dict[str, str],
]:
    """Merge project-level E2E defaults with per-run overrides while keeping credentials isolated.

    Returns `(base_url, frontend_service_mode, dev_server_command, dev_server_ready_url,
    dev_server_env, child_env_overrides)`.
    """
    proj = project_config or ProjectE2eConfig()

    resolved_base_url = _reject_url_credentials(
        (base_url if base_url is not None and base_url.strip() else proj.base_url),
        "base_url",
    )
    if not resolved_base_url:
        raise ValueError("请提供被测前端 Base URL（或先在项目级 E2E 配置中设置默认 Base URL）。")

    resolved_backend_url = _reject_url_credentials(
        (backend_url if backend_url is not None and backend_url.strip() else proj.backend_url),
        "backend_url",
    )

    if frontend_service_mode is not None:
        resolved_mode: Literal["external", "managed"] = frontend_service_mode
    elif dev_server_command:
        resolved_mode = "managed"
    else:
        resolved_mode = proj.frontend_service_mode

    resolved_cmd: list[str] | None = None
    if resolved_mode == "managed":
        raw_cmd = dev_server_command if dev_server_command is not None else proj.dev_server_command
        cleaned_cmd = [part.strip() for part in raw_cmd if part.strip()]
        if not cleaned_cmd:
            raise ValueError("frontend_service_mode='managed' 必须提供非空的 dev_server_command。")
        resolved_cmd = cleaned_cmd

    resolved_ready_url = _reject_url_credentials(
        (
            dev_server_ready_url
            if dev_server_ready_url is not None and dev_server_ready_url.strip()
            else proj.dev_server_ready_url
        ),
        "dev_server_ready_url",
    ) or None

    # Frontend dev server env: strictly isolated from test auth/vision credentials
    merged_dev_env: dict[str, str] = dict(proj.dev_server_env)
    if dev_server_env:
        merged_dev_env.update(dev_server_env)
    if resolved_backend_url and "E2E_BACKEND_URL" not in merged_dev_env:
        merged_dev_env["E2E_BACKEND_URL"] = resolved_backend_url
    for k in list(merged_dev_env.keys()):
        if _SENSITIVE_KEY_RE.search(k):
            raise ValueError(f"前端 Dev Server 环境变量禁止传入敏感凭证键 {k!r}。")

    # E2E child process env: starts from project non-secret e2e_env, then per-run overrides
    merged_child_env: dict[str, str] = dict(proj.e2e_env)
    if env_overrides:
        merged_child_env.update(env_overrides)
    if resolved_backend_url:
        merged_child_env["E2E_BACKEND_URL"] = resolved_backend_url

    # Vision model config
    resolved_openai_base = _reject_url_credentials(
        (
            openai_base_url
            if openai_base_url is not None and openai_base_url.strip()
            else proj.openai_base_url
        ),
        "openai_base_url",
    )
    resolved_model = (
        midscene_model_name.strip()
        if midscene_model_name is not None and midscene_model_name.strip()
        else proj.midscene_model_name.strip()
    )
    if resolved_openai_base:
        merged_child_env["OPENAI_BASE_URL"] = resolved_openai_base
    if resolved_model:
        merged_child_env["MIDSCENE_MODEL_NAME"] = resolved_model
    if openai_api_key and openai_api_key.strip():
        merged_child_env["OPENAI_API_KEY"] = openai_api_key.strip()

    # Auth config (credentials are ephemeral in child env only)
    resolved_auth_mode = auth_mode if auth_mode is not None else proj.auth_mode
    if resolved_auth_mode == "cookie":
        cookie_val = (auth_cookie or "").strip() or merged_child_env.get("E2E_AUTH_COOKIE", "").strip()
        if not cookie_val:
            raise ValueError("认证模式为 cookie 时必须提供临时 Cookie（E2E_AUTH_COOKIE）。")
        merged_child_env["E2E_AUTH_COOKIE"] = cookie_val
        for key in ("E2E_LOGIN_URL", "E2E_AUTH_USER", "E2E_AUTH_PASS"):
            merged_child_env.pop(key, None)
    elif resolved_auth_mode == "password":
        resolved_login = _reject_url_credentials(
            (login_url if login_url is not None and login_url.strip() else proj.login_url)
            or merged_child_env.get("E2E_LOGIN_URL", ""),
            "login_url",
        )
        resolved_user = (
            (auth_user.strip() if auth_user is not None and auth_user.strip() else proj.auth_user.strip())
            or merged_child_env.get("E2E_AUTH_USER", "").strip()
        )
        resolved_pass = auth_pass if auth_pass else merged_child_env.get("E2E_AUTH_PASS", "")
        if not (resolved_login and resolved_user and resolved_pass):
            raise ValueError("认证模式为 password 时必须同时提供 login_url、auth_user 和 auth_pass。")
        merged_child_env["E2E_LOGIN_URL"] = resolved_login
        merged_child_env["E2E_AUTH_USER"] = resolved_user
        merged_child_env["E2E_AUTH_PASS"] = resolved_pass
        merged_child_env.pop("E2E_AUTH_COOKIE", None)
    elif resolved_auth_mode == "none" and auth_mode == "none":
        for key in ("E2E_AUTH_COOKIE", "E2E_LOGIN_URL", "E2E_AUTH_USER", "E2E_AUTH_PASS"):
            merged_child_env.pop(key, None)

    return (
        resolved_base_url,
        resolved_mode,
        resolved_cmd,
        resolved_ready_url,
        merged_dev_env,
        merged_child_env,
    )
