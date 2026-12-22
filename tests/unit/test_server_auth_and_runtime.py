"""Tests for single-machine ServerRuntimeConfig, simple Cookie auth, CSRF, healthz, and repo bounds."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agentforge.control.controller import WorkflowController
from agentforge.requirements.store import RequirementStore
from agentforge.server.app import create_app
from agentforge.server.auth import verify_password
from agentforge.server.runtime import load_runtime_config


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=path, check=True)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


def _make_pbkdf2(password: str, salt: str = "testsalt") -> str:
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000).hex()
    return f"pbkdf2_sha256${salt}${digest}"


def test_verify_password_supports_plain_and_pbkdf2() -> None:
    assert verify_password("secret123", "secret123")
    assert not verify_password("wrong", "secret123")
    hashed = _make_pbkdf2("s3cr3t!")
    assert verify_password("s3cr3t!", hashed)
    assert not verify_password("wrong", hashed)


@pytest.mark.asyncio
async def test_simple_auth_cookie_csrf_actor_restart_persistence_and_bearer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = tmp_path / "hub"
    repo_root = _init_git_repo(tmp_path / "repos" / "orders")
    outside_repo = _init_git_repo(tmp_path / "outside" / "forbidden")

    monkeypatch.setenv("AGENTFORGE_DEPLOY_MODE", "server")
    monkeypatch.setenv("AGENTFORGE_AUTH_MODE", "simple")
    monkeypatch.setenv("AGENTFORGE_USERS", f"alice:{_make_pbkdf2('alice-pass')},bob:bob-pass")
    monkeypatch.setenv("AGENTFORGE_API_TOKEN", "af-cli-bearer-token")
    monkeypatch.setenv("AGENTFORGE_PUBLIC_URL", "https://af.company.example")
    monkeypatch.setenv("AGENTFORGE_TRUST_PROXY", "true")
    monkeypatch.setenv("AGENTFORGE_ALLOWED_REPO_ROOTS", str(tmp_path / "repos"))
    monkeypatch.setenv("AGENTFORGE_MAX_UPLOAD_MB", "1")
    monkeypatch.setenv("AGENTFORGE_ENABLE_SELF_PR", "false")
    monkeypatch.delenv("AGENTFORGE_SESSION_SECRET", raising=False)

    req_store = RequirementStore(hub)
    runtime = load_runtime_config(port=8767, hub_root=hub)
    ctrl = WorkflowController(repo_root, surface="web")
    app = create_app(ctrl, port=8767, requirement_store=req_store, runtime=runtime)

    transport = httpx.ASGITransport(app=app)
    # Verify reverse-proxy HTTPS detection sets Secure even when upstream sees http://
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as proxy_client:
        proxied_login = await proxy_client.post(
            "/api/auth/login",
            json={"username": "bob", "password": "bob-pass"},
            headers={
                "Origin": "https://af.company.example",
                "X-Forwarded-Proto": "https",
            },
        )
        assert proxied_login.status_code == 200
        assert "HttpOnly" in proxied_login.headers.get("set-cookie", "")
        assert "Secure" in proxied_login.headers.get("set-cookie", "")

    async with httpx.AsyncClient(transport=transport, base_url="https://af.company.example") as client:
        # 1. Public healthz & auth/me stay accessible without login; HTML does not leak token
        health = await client.get("/api/healthz")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert health.json()["deploy_mode"] == "server"
        assert health.json()["auth_enabled"] is True

        me_before = await client.get("/api/auth/me")
        assert me_before.status_code == 200
        assert me_before.json()["authenticated"] is False
        assert me_before.json()["csrf_token"] is None

        index_html = await client.get("/")
        assert "__AF_TOKEN__" not in index_html.text

        # 2. Protected GET endpoints return 401 before login
        assert (await client.get("/api/requirements")).status_code == 401
        assert (await client.get("/api/runs")).status_code == 401

        # 3. Wrong credentials fail with 401
        bad_login = await client.post(
            "/api/auth/login",
            json={"username": "alice", "password": "wrong"},
            headers={"Origin": "https://af.company.example"},
        )
        assert bad_login.status_code == 401

        # 4. Forbidden origin rejected even on login
        evil_login = await client.post(
            "/api/auth/login",
            json={"username": "alice", "password": "alice-pass"},
            headers={"Origin": "https://evil.attacker.example"},
        )
        assert evil_login.status_code == 403

        # 5. Valid login sets HttpOnly Secure cookie and returns CSRF token
        ok_login = await client.post(
            "/api/auth/login",
            json={"username": "alice", "password": "alice-pass"},
            headers={"Origin": "https://af.company.example"},
        )
        assert ok_login.status_code == 200
        assert "HttpOnly" in ok_login.headers.get("set-cookie", "")
        assert "Secure" in ok_login.headers.get("set-cookie", "")
        csrf = ok_login.json()["csrf_token"]
        assert csrf
        assert ok_login.json()["username"] == "alice"

        # 6. Authenticated GET works with cookie
        assert (await client.get("/api/requirements")).status_code == 200

        # 7. Mutating request requires matching X-AF-Token and allowed repo root
        project_payload = {
            "project_id": "sales",
            "name": "Sales",
            "repositories": [{"repo_id": "orders", "path": str(repo_root), "base_ref": "HEAD"}],
        }
        no_csrf = await client.put(
            "/api/business-projects",
            json=project_payload,
            headers={"Origin": "https://af.company.example"},
        )
        assert no_csrf.status_code == 403

        saved = await client.put(
            "/api/business-projects",
            json=project_payload,
            headers={"Origin": "https://af.company.example", "X-AF-Token": csrf},
        )
        assert saved.status_code == 200

        # Outside allowed_repo_roots rejected
        outside_resp = await client.put(
            "/api/business-projects",
            json={
                "project_id": "bad",
                "name": "Bad",
                "repositories": [{"repo_id": "ext", "path": str(outside_repo), "base_ref": "HEAD"}],
            },
            headers={"Origin": "https://af.company.example", "X-AF-Token": csrf},
        )
        assert outside_resp.status_code == 422

        # 8. Oversized Content-Length rejected with 413
        huge_resp = await client.post(
            "/api/requirements",
            headers={
                "Origin": "https://af.company.example",
                "X-AF-Token": csrf,
                "Content-Length": str(5 * 1024 * 1024),
            },
            content=b"x",
        )
        assert huge_resp.status_code == 413

        # 9. Self-PR disabled in server mode returns 403
        pr_blocked = await client.post(
            "/api/runs/run_fake/reviews/rev_1/suggestions/sug_1/pull-request",
            headers={"Origin": "https://af.company.example", "X-AF-Token": csrf},
        )
        assert pr_blocked.status_code == 403

        # 10. Simulate server restart: session cookie stays valid via persisted hub/.session_secret
        assert (hub / ".session_secret").is_file()
        runtime_restarted = load_runtime_config(port=8767, hub_root=hub)
        assert runtime_restarted.session_secret == runtime.session_secret
        app2 = create_app(ctrl, port=8767, requirement_store=req_store, runtime=runtime_restarted)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app2),
            base_url="https://af.company.example",
            cookies=client.cookies,
        ) as client2:
            me_after = await client2.get("/api/auth/me")
            assert me_after.status_code == 200
            assert me_after.json()["authenticated"] is True
            assert me_after.json()["username"] == "alice"

        # 11. Logout clears cookie
        out = await client.post(
            "/api/auth/logout",
            headers={"Origin": "https://af.company.example", "X-AF-Token": csrf},
        )
        assert out.status_code == 200
        assert (await client.get("/api/requirements")).status_code == 401

        # 12. Bearer API token works without browser cookie
        bearer_ok = await client.get(
            "/api/requirements",
            headers={"Authorization": "Bearer af-cli-bearer-token"},
        )
        assert bearer_ok.status_code == 200


def test_simple_auth_requires_users_or_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFORGE_AUTH_MODE", "simple")
    monkeypatch.delenv("AGENTFORGE_USERS", raising=False)
    monkeypatch.delenv("AGENTFORGE_ACCESS_PASSWORD", raising=False)
    with pytest.raises(ValueError, match="AGENTFORGE_USERS"):
        load_runtime_config(port=8767, hub_root=tmp_path)


@pytest.mark.asyncio
async def test_auth_off_preserves_legacy_local_console_behavior(tmp_path: Path) -> None:
    store = RequirementStore(tmp_path / "hub")
    app = create_app(SimpleNamespace(), port=8765, session_token="legacy-tok", requirement_store=store)  # type: ignore[arg-type]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        me = await client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["auth_enabled"] is False
        assert me.json()["authenticated"] is True
        assert me.json()["csrf_token"] == "legacy-tok"
        assert (await client.get("/api/requirements")).status_code == 200
        html = await client.get("/")
        assert 'window.__AF_TOKEN__="legacy-tok"' in html.text
