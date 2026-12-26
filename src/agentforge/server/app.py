"""FastAPI Web Console app (local 127.0.0.1 and single-machine server deployment)."""

from __future__ import annotations

import asyncio
import secrets
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from agentforge.control.controller import WorkflowController
from agentforge.e2e.runner import recover_stale_e2e_runs
from agentforge.kernel.concurrency import get_resource_limiter
from agentforge.kernel.redactor import redact_text
from agentforge.kernel.sandbox import diagnose_sandbox
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.store import RequirementStore
from agentforge.reviews.service import ReviewService
from agentforge.server._external_routes import build_external_router
from agentforge.server.auth import build_auth_router, guard_request
from agentforge.server.jobs import RequirementJobManager
from agentforge.server.managed_config import build_managed_config_router
from agentforge.server.recovery import recover_interrupted_runs, shutdown_background_work
from agentforge.server.requirements import build_requirement_router
from agentforge.server.reviews import build_review_router
from agentforge.server.routes import build_api_router
from agentforge.server.runtime import ServerRuntimeConfig, load_runtime_config

UI_DIST_DIR = Path(__file__).resolve().parent.parent / "ui_dist"


def create_app(
    controller: WorkflowController,
    port: int = 8765,
    session_token: str | None = None,
    requirement_store: RequirementStore | None = None,
    runtime: ServerRuntimeConfig | None = None,
) -> FastAPI:
    token = session_token or secrets.token_urlsafe(32)
    requirements = RequirementController(controller, requirement_store)
    rt = runtime or load_runtime_config(port=port, hub_root=requirements.store.root)
    jobs = RequirementJobManager()
    review_service = ReviewService(requirements)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        await asyncio.to_thread(requirements.recover_managed)
        await recover_stale_e2e_runs(requirements.store, requirements.store.root / "e2e_runs")
        await recover_interrupted_runs(requirements, auto_resume=rt.auto_resume_on_restart)
        worker = asyncio.create_task(requirements.publication_worker())
        try:
            yield
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
            await shutdown_background_work(
                requirements, jobs=jobs, review_tasks=review_service.tasks
            )

    app = FastAPI(title="AgentForge Console", version="0.1.0", lifespan=_lifespan)
    app.state.session_token = token
    app.state.controller = controller
    app.state.requirements = requirements
    app.state.runtime = rt
    app.state.jobs = jobs

    @app.exception_handler(RequestValidationError)
    async def invalid_input(_request, exc):
        errors = [
            {"loc": entry["loc"], "type": entry["type"], "msg": redact_text(entry["msg"])}
            for entry in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": errors})

    @app.middleware("http")
    async def auth_csrf_and_origin_guard(request: Request, call_next):
        blocked = await guard_request(request, rt, token)
        if blocked is not None:
            return blocked
        return await call_next(request)

    @app.get("/api/healthz")
    def healthz():
        try:
            with requirements.store.connect() as conn:
                conn.execute("SELECT 1").fetchone()
        except Exception as exc:
            return JSONResponse(
                status_code=503,
                content={"status": "error", "detail": redact_text(str(exc))},
            )
        sandbox = diagnose_sandbox()
        return {
            "status": "ok",
            "deploy_mode": rt.deploy_mode,
            "auth_enabled": rt.auth_mode == "simple",
            "sandbox": sandbox,
            "concurrency": get_resource_limiter().snapshot(),
            "active_jobs": jobs.active_count(),
        }

    app.include_router(build_auth_router(rt, token))
    app.include_router(build_api_router(controller, requirements.for_run))
    app.include_router(build_external_router(requirements))
    app.include_router(build_requirement_router(requirements, jobs=jobs, runtime=rt))
    app.include_router(
        build_review_router(requirements, service=review_service, enable_self_pr=rt.enable_self_pr)
    )
    app.include_router(build_managed_config_router(requirements))

    assets_dir = UI_DIST_DIR / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    def _render_index() -> HTMLResponse:
        index_file = UI_DIST_DIR / "index.html"
        # Only inject static session token into HTML when auth is disabled (local loopback mode).
        inject = (
            f'<meta name="af-token" content="{token}" />'
            f'<script>window.__AF_TOKEN__="{token}";</script>'
            if rt.auth_mode == "off"
            else ""
        )
        if index_file.is_file():
            html = index_file.read_text(encoding="utf-8")
            if inject:
                if "</head>" in html:
                    html = html.replace("</head>", f"  {inject}\n</head>", 1)
                else:
                    html = inject + html
            return HTMLResponse(html)
        return HTMLResponse(
            f"<html><head>{inject}</head>"
            "<body><h1>AgentForge Console</h1><p>UI static assets not built yet. Run `pnpm build` in web/.</p></body></html>"
        )

    @app.get("/", response_class=HTMLResponse)
    def serve_root():
        return _render_index()

    @app.get("/{full_path:path}", response_class=HTMLResponse)
    def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            return JSONResponse(status_code=404, content={"detail": "Not found"})
        candidate = (UI_DIST_DIR / full_path).resolve()
        try:
            candidate.relative_to(UI_DIST_DIR.resolve())
            if candidate.is_file():
                from fastapi.responses import FileResponse

                return FileResponse(candidate)
        except ValueError:
            pass
        return _render_index()

    return app
