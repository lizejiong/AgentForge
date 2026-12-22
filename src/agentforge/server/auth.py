"""Lightweight config-driven Cookie auth, CSRF defense, and actor propagation."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections import defaultdict
from dataclasses import dataclass

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from agentforge.server.runtime import ServerRuntimeConfig

SESSION_COOKIE_NAME = "af_session"
_MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})
_PUBLIC_API_PATHS = frozenset(
    {
        "/api/healthz",
        "/api/auth/me",
        "/api/auth/login",
        "/api/auth/logout",
    }
)
_RATE_LIMIT_WINDOW_SEC = 300.0
_RATE_LIMIT_MAX_FAILURES = 10


@dataclass(frozen=True)
class AuthSession:
    username: str
    csrf_token: str
    expires_at: int


class LoginRequest(BaseModel):
    username: str = ""
    password: str


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(encoded: str) -> bytes:
    pad = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + pad)


def _sign(secret: str, payload_b64: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()


def issue_session_cookie(username: str, secret: str, ttl_sec: int) -> tuple[str, AuthSession]:
    exp = int(time.time()) + ttl_sec
    csrf = secrets.token_urlsafe(32)
    payload = json.dumps({"u": username, "e": exp, "c": csrf}, separators=(",", ":")).encode("utf-8")
    body = _b64url_encode(payload)
    sig = _sign(secret, body)
    return f"{body}.{sig}", AuthSession(username=username, csrf_token=csrf, expires_at=exp)


def verify_session_cookie(cookie_val: str | None, secret: str) -> AuthSession | None:
    if not cookie_val or "." not in cookie_val:
        return None
    body, sig = cookie_val.rsplit(".", 1)
    expected = _sign(secret, body)
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(_b64url_decode(body).decode("utf-8"))
        username = str(data.get("u") or "").strip()
        exp = int(data.get("e") or 0)
        csrf = str(data.get("c") or "")
    except Exception:
        return None
    if not username or not csrf or exp <= int(time.time()):
        return None
    return AuthSession(username=username, csrf_token=csrf, expires_at=exp)


def verify_password(candidate: str, stored: str) -> bool:
    """Support plain password or `pbkdf2_sha256$<salt>$<hex>` hash."""
    if stored.startswith("pbkdf2_sha256$"):
        parts = stored.split("$")
        if len(parts) == 3:
            _, salt, expected_hex = parts
            derived = hashlib.pbkdf2_hmac(
                "sha256", candidate.encode("utf-8"), salt.encode("utf-8"), 200_000
            ).hex()
            return hmac.compare_digest(derived, expected_hex)
        return False
    return hmac.compare_digest(candidate, stored)


def resolve_actor(request: Request) -> str:
    actor = getattr(request.state, "actor", None)
    return str(actor) if actor else "web-user"


def request_scheme(request: Request, trust_proxy: bool) -> str:
    if trust_proxy:
        fwd = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        if fwd in {"http", "https"}:
            return fwd
    return request.url.scheme or "http"


def request_host(request: Request, trust_proxy: bool) -> str | None:
    if trust_proxy:
        fwd = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
        if fwd:
            return fwd
    return request.headers.get("host")


class _LoginRateLimiter:
    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = defaultdict(list)

    def _prune(self, key: str, now: float) -> list[float]:
        cutoff = now - _RATE_LIMIT_WINDOW_SEC
        recent = [ts for ts in self._failures.get(key, []) if ts >= cutoff]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def is_limited(self, key: str) -> bool:
        return len(self._prune(key, time.monotonic())) >= _RATE_LIMIT_MAX_FAILURES

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        recent = self._prune(key, now)
        recent.append(now)
        self._failures[key] = recent

    def clear(self, key: str) -> None:
        self._failures.pop(key, None)


def _client_ip(request: Request, trust_proxy: bool) -> str:
    if trust_proxy:
        fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if fwd:
            return fwd
    return request.client.host if request.client else "unknown"


def _auth_meta(runtime: ServerRuntimeConfig) -> dict[str, object]:
    return {
        "auth_enabled": runtime.auth_mode == "simple",
        "deploy_mode": runtime.deploy_mode,
        "instance_name": runtime.instance_name,
        "enable_self_pr": runtime.enable_self_pr,
        "single_password_only": runtime.auth_mode == "simple" and list(runtime.users.keys()) == ["admin"],
    }


def build_auth_router(runtime: ServerRuntimeConfig, fallback_csrf_token: str) -> APIRouter:
    router = APIRouter(prefix="/api/auth")
    limiter = _LoginRateLimiter()

    @router.get("/me")
    def auth_me(request: Request):
        meta = _auth_meta(runtime)
        if runtime.auth_mode == "off":
            return {
                **meta,
                "authenticated": True,
                "username": "web-user",
                "csrf_token": fallback_csrf_token,
            }
        session = verify_session_cookie(request.cookies.get(SESSION_COOKIE_NAME), runtime.session_secret)
        if session is None:
            return {
                **meta,
                "authenticated": False,
                "username": None,
                "csrf_token": None,
            }
        return {
            **meta,
            "authenticated": True,
            "username": session.username,
            "csrf_token": session.csrf_token,
        }

    @router.post("/login")
    def auth_login(body: LoginRequest, request: Request, response: Response):
        if runtime.auth_mode == "off":
            return {
                **_auth_meta(runtime),
                "authenticated": True,
                "username": "web-user",
                "csrf_token": fallback_csrf_token,
            }
        ip = _client_ip(request, runtime.trust_proxy)
        if limiter.is_limited(ip):
            raise HTTPException(status_code=429, detail="登录失败次数过多，请 5 分钟后再试。")

        username = body.username.strip()
        if not username and len(runtime.users) == 1:
            username = next(iter(runtime.users))
        stored = runtime.users.get(username)
        if not stored or not verify_password(body.password, stored):
            limiter.record_failure(ip)
            raise HTTPException(status_code=401, detail="用户名或密码错误。")

        limiter.clear(ip)
        cookie_val, session = issue_session_cookie(username, runtime.session_secret, runtime.session_ttl_sec)
        scheme = request_scheme(request, runtime.trust_proxy)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=cookie_val,
            max_age=runtime.session_ttl_sec,
            httponly=True,
            samesite="lax",
            secure=(scheme == "https"),
            path="/",
        )
        return {
            **_auth_meta(runtime),
            "authenticated": True,
            "username": session.username,
            "csrf_token": session.csrf_token,
        }

    @router.post("/logout")
    def auth_logout(response: Response):
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return {"ok": True}

    return router


async def guard_request(
    request: Request,
    runtime: ServerRuntimeConfig,
    fallback_csrf_token: str,
) -> JSONResponse | None:
    """Validate upload size, origin, authentication, and CSRF token. Returns error response or None."""
    path = request.url.path
    method = request.method.upper()

    # 1. Enforce max upload body limit on mutating requests
    if method in _MUTATING_METHODS:
        raw_len = request.headers.get("content-length")
        if raw_len and raw_len.isdigit() and int(raw_len) > runtime.max_upload_bytes:
            limit_mb = runtime.max_upload_bytes // (1024 * 1024)
            return JSONResponse(
                status_code=413,
                content={"detail": f"请求体超过单机上传上限（{limit_mb} MB）。"},
            )

    if not path.startswith("/api/"):
        request.state.actor = "web-user"
        return None

    scheme = request_scheme(request, runtime.trust_proxy)
    host = request_host(request, runtime.trust_proxy)

    # 2. Always enforce Origin check on mutating API calls (including /api/auth/login)
    if method in _MUTATING_METHODS:
        origin = request.headers.get("origin")
        if origin and not runtime.is_origin_allowed(origin, request_host=host, scheme=scheme):
            return JSONResponse(status_code=403, content={"detail": f"Forbidden Origin: {origin}"})

    # 3. Public API endpoints (/api/healthz, /api/auth/*)
    if path in _PUBLIC_API_PATHS:
        request.state.actor = "web-user"
        return None

    # 4. Mode: auth off (preserve exact legacy local console CSRF behavior)
    if runtime.auth_mode == "off":
        request.state.actor = "web-user"
        if method in _MUTATING_METHODS:
            req_token = request.headers.get("x-af-token")
            if req_token != fallback_csrf_token:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Invalid or missing X-AF-Token header"},
                )
        return None

    # 5. Mode: auth simple — check Bearer API token first (for CLI/automation)
    auth_header = request.headers.get("authorization", "")
    if runtime.api_token and auth_header.startswith("Bearer "):
        provided = auth_header[7:].strip()
        if hmac.compare_digest(provided, runtime.api_token):
            request.state.actor = "api-token"
            return None

    # 6. Mode: auth simple — validate signed HttpOnly session cookie (covers GET, SSE, media, POST)
    session = verify_session_cookie(request.cookies.get(SESSION_COOKIE_NAME), runtime.session_secret)
    if session is None:
        return JSONResponse(
            status_code=401,
            content={"detail": "未登录或会话已过期，请先登录。"},
        )

    request.state.actor = session.username
    if method in _MUTATING_METHODS:
        req_token = request.headers.get("x-af-token") or ""
        if not hmac.compare_digest(req_token, session.csrf_token):
            return JSONResponse(
                status_code=403,
                content={"detail": "Invalid or missing X-AF-Token header"},
            )
    return None
