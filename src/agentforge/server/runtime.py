"""Single-machine server runtime configuration (origins, proxy, auth, repo boundaries, limits)."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

DeployMode = Literal["local", "server"]
AuthMode = Literal["off", "simple"]


def _bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _normalize_origin(raw: str) -> str | None:
    text = raw.strip().rstrip("/")
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def parse_static_users(
    users_env: str | None = None,
    access_password: str | None = None,
) -> dict[str, str]:
    """Parse `AGENTFORGE_USERS` (`alice:pass1,bob:pass2`) or single `AGENTFORGE_ACCESS_PASSWORD`."""
    raw = os.environ.get("AGENTFORGE_USERS", "") if users_env is None else users_env
    users: dict[str, str] = {}
    for entry in raw.replace("\n", ",").split(","):
        item = entry.strip()
        if not item:
            continue
        if ":" not in item:
            raise ValueError("AGENTFORGE_USERS 条目格式必须为 username:password（逗号分隔）。")
        username, password = item.split(":", 1)
        username = username.strip()
        if not username or not password:
            raise ValueError("AGENTFORGE_USERS 中用户名和密码均不能为空。")
        users[username] = password
    pwd = (
        os.environ.get("AGENTFORGE_ACCESS_PASSWORD", "")
        if access_password is None
        else access_password
    ).strip()
    if not users and pwd:
        users["admin"] = pwd
    return users


def _load_or_create_session_secret(hub_root: Path | None) -> str:
    explicit = os.environ.get("AGENTFORGE_SESSION_SECRET", "").strip()
    if explicit:
        return explicit
    if hub_root is not None:
        secret_file = hub_root / ".session_secret"
        try:
            if secret_file.is_file():
                existing = secret_file.read_text(encoding="utf-8").strip()
                if len(existing) >= 32:
                    return existing
            hub_root.mkdir(parents=True, exist_ok=True)
            generated = secrets.token_urlsafe(48)
            fd = os.open(str(secret_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, (generated + "\n").encode("utf-8"))
            finally:
                os.close(fd)
            return generated
        except OSError:
            pass
    return secrets.token_urlsafe(48)


@dataclass(frozen=True)
class ServerRuntimeConfig:
    deploy_mode: DeployMode
    instance_name: str
    host: str
    port: int
    public_url: str | None
    allowed_origins: frozenset[str]
    trust_proxy: bool
    auth_mode: AuthMode
    users: dict[str, str]
    api_token: str | None
    session_secret: str
    session_ttl_sec: int
    allowed_repo_roots: tuple[Path, ...]
    max_upload_bytes: int
    enable_self_pr: bool
    auto_resume_on_restart: bool

    def is_origin_allowed(
        self,
        origin: str | None,
        *,
        request_host: str | None = None,
        scheme: str = "http",
    ) -> bool:
        if not origin:
            return True
        normalized = _normalize_origin(origin)
        if not normalized:
            return False
        if normalized in self.allowed_origins:
            return True
        if self.deploy_mode == "server" and request_host:
            same_origin = _normalize_origin(f"{scheme}://{request_host}")
            if same_origin and normalized == same_origin:
                return True
        return False

    def validate_repo_path_allowed(self, repo_path: Path) -> None:
        """Enforce managed repository root boundaries in server mode."""
        if not self.allowed_repo_roots:
            return
        resolved = repo_path.expanduser().resolve()
        for root in self.allowed_repo_roots:
            if resolved == root or resolved.is_relative_to(root):
                return
        roots_text = ", ".join(str(r) for r in self.allowed_repo_roots)
        raise ValueError(
            f"仓库路径不在允许的托管目录范围内（{roots_text}）：{resolved}"
        )


def load_runtime_config(
    *,
    port: int = 8765,
    host: str | None = None,
    public_url: str | None = None,
    hub_root: Path | None = None,
) -> ServerRuntimeConfig:
    raw_mode = os.environ.get("AGENTFORGE_DEPLOY_MODE", "local").strip().lower()
    deploy_mode: DeployMode = "server" if raw_mode == "server" else "local"

    effective_host = (
        host
        or os.environ.get("AGENTFORGE_HOST", "").strip()
        or ("0.0.0.0" if deploy_mode == "server" else "127.0.0.1")
    )
    effective_public_raw = (public_url or os.environ.get("AGENTFORGE_PUBLIC_URL", "")).strip().rstrip("/")
    effective_public = effective_public_raw or None

    origins: set[str] = {
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
        "http://testserver",
    }
    if effective_public:
        norm = _normalize_origin(effective_public)
        if norm:
            origins.add(norm)
    for item in os.environ.get("AGENTFORGE_ALLOWED_ORIGINS", "").split(","):
        norm = _normalize_origin(item)
        if norm:
            origins.add(norm)

    raw_auth = os.environ.get("AGENTFORGE_AUTH_MODE", "off").strip().lower()
    auth_mode: AuthMode = "simple" if raw_auth == "simple" else "off"
    users = parse_static_users() if auth_mode == "simple" else {}
    if auth_mode == "simple" and not users:
        raise ValueError(
            "启用 AGENTFORGE_AUTH_MODE=simple 时，必须配置 AGENTFORGE_USERS 或 AGENTFORGE_ACCESS_PASSWORD。"
        )

    api_token = os.environ.get("AGENTFORGE_API_TOKEN", "").strip() or None
    session_secret = _load_or_create_session_secret(hub_root)

    roots: list[Path] = []
    raw_roots = os.environ.get("AGENTFORGE_ALLOWED_REPO_ROOTS", "").strip()
    if raw_roots:
        for entry in raw_roots.split(os.pathsep):
            text = entry.strip()
            if text:
                roots.append(Path(text).expanduser().resolve())
    elif deploy_mode == "server":
        default_root = os.environ.get("AGENTFORGE_REPO_ROOT", "").strip()
        if default_root:
            roots.append(Path(default_root).expanduser().resolve())

    max_upload_mb = _int_env("AGENTFORGE_MAX_UPLOAD_MB", 50, minimum=1)
    instance_name = os.environ.get("AGENTFORGE_INSTANCE_NAME", "").strip() or "AgentForge"

    return ServerRuntimeConfig(
        deploy_mode=deploy_mode,
        instance_name=instance_name,
        host=effective_host,
        port=port,
        public_url=effective_public,
        allowed_origins=frozenset(origins),
        trust_proxy=_bool_env("AGENTFORGE_TRUST_PROXY", deploy_mode == "server"),
        auth_mode=auth_mode,
        users=users,
        api_token=api_token,
        session_secret=session_secret,
        session_ttl_sec=_int_env("AGENTFORGE_SESSION_TTL_SEC", 7 * 24 * 3600, minimum=300),
        allowed_repo_roots=tuple(dict.fromkeys(roots)),
        max_upload_bytes=max_upload_mb * 1024 * 1024,
        enable_self_pr=_bool_env("AGENTFORGE_ENABLE_SELF_PR", deploy_mode == "local"),
        auto_resume_on_restart=_bool_env("AGENTFORGE_AUTO_RESUME_ON_RESTART", False),
    )
