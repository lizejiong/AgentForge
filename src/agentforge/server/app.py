"""FastAPI local Web Console app (127.0.0.1 only, Origin + X-AF-Token CSRF defense, static ui_dist serving)."""

from __future__ import annotations

import secrets
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from agentforge.control.controller import WorkflowController
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.store import RequirementStore
from agentforge.server.managed_config import build_managed_config_router
from agentforge.server.requirements import build_requirement_router
from agentforge.server.reviews import build_review_router
from agentforge.server.routes import build_api_router

UI_DIST_DIR = Path(__file__).resolve().parent.parent / "ui_dist"
_MUTATING_METHODS = {"POST", "PUT", "DELETE", "PATCH"}


def create_app(
    controller: WorkflowController,
    port: int = 8765,
    session_token: str | None = None,
    requirement_store: RequirementStore | None = None,
) -> FastAPI:
    token = session_token or secrets.token_urlsafe(32)
    allowed_origins = {
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
        "http://testserver",
    }

    app = FastAPI(title="AgentForge Local Console", version="0.1.0")
    app.state.session_token = token
    app.state.controller = controller

    @app.middleware("http")
    async def csrf_and_origin_guard(request: Request, call_next):
        if request.url.path.startswith("/api/") and request.method in _MUTATING_METHODS:
            origin = request.headers.get("origin")
            if origin and origin not in allowed_origins:
                return JSONResponse(
                    status_code=403,
                    content={"detail": f"Forbidden Origin: {origin}"},
                )
            req_token = request.headers.get("x-af-token")
            if req_token != token:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Invalid or missing X-AF-Token header"},
                )
        return await call_next(request)

    requirements = RequirementController(controller, requirement_store)
    app.include_router(build_api_router(controller, requirements.for_run))
    app.include_router(build_requirement_router(requirements))
    app.include_router(build_review_router(requirements))
    app.include_router(build_managed_config_router(requirements))

    assets_dir = UI_DIST_DIR / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    def _render_index() -> HTMLResponse:
        index_file = UI_DIST_DIR / "index.html"
        if index_file.is_file():
            html = index_file.read_text(encoding="utf-8")
            inject = (
                f'<meta name="af-token" content="{token}" />'
                f'<script>window.__AF_TOKEN__="{token}";</script>'
            )
            if "</head>" in html:
                html = html.replace("</head>", f"  {inject}\n</head>", 1)
            else:
                html = inject + html
            return HTMLResponse(html)
        return HTMLResponse(
            f"<html><head><meta name='af-token' content='{token}'/></head>"
            "<body><h1>AgentForge Local Console</h1><p>UI static assets not built yet. Run `pnpm build` in web/.</p></body></html>"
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
