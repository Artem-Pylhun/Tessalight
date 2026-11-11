"""FastAPI localhost application with Host, Origin, and SameSite=Strict cookie protection."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
import sqlite3

from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.api import (
    routes_a2a,
    routes_agentic,
    routes_approvals,
    routes_handoffs,
    routes_projects,
    routes_runs,
    routes_settings,
    routes_tasks,
    routes_work_items,
)
from app.api.deps import build_dashboard_context, get_db, get_settings, templates
from app.config import Settings
from app.db import init_db
from app.security import (
    SESSION_COOKIE_NAME,
    generate_session_token,
    is_valid_localhost_host,
    is_valid_localhost_origin,
    verify_session_token,
)
from app.services import (
    ConflictError,
    NotFoundError,
    SecurityViolationError,
    ServiceError,
    ValidationError,
)

STATIC_DIR = Path(__file__).resolve().parent / "ui" / "static"
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def create_app(settings: Settings | None = None, *, start_worker: bool = False) -> FastAPI:
    resolved_settings = settings if settings is not None else Settings.from_env()
    init_db(resolved_settings.db_path)

    # Startup recovery for stale RUNNING runs
    from app.db import connect_db
    conn = connect_db(resolved_settings.db_path)
    try:
        from app.services.runs import RunService
        RunService(conn, settings=resolved_settings).recover_stale_runs()
        RunService(conn, settings=resolved_settings).close_answered_paused_runs()
    finally:
        conn.close()

    from app.services.worker import RunWorker
    worker = RunWorker(resolved_settings)
    if start_worker:
        worker.start()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_worker and worker is not None and not getattr(worker, "_running", False):
            worker.start()
        yield
        if worker is not None:
            worker.stop()

    app = FastAPI(
        title="Tessella Project Companion",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.settings = resolved_settings
    app.state.session_token = generate_session_token()
    app.state.worker = worker

    @app.middleware("http")
    async def localhost_security_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        cfg: Settings = request.app.state.settings
        expected_token: str = request.app.state.session_token

        host_header = request.headers.get("host")
        if not is_valid_localhost_host(host_header, allowed_port=cfg.port):
            return JSONResponse(
                {"detail": "Forbidden: invalid Host header."},
                status_code=403,
            )

        if request.method.upper() in MUTATING_METHODS:
            origin_header = request.headers.get("origin")
            if not is_valid_localhost_origin(origin_header, allowed_port=cfg.port):
                return JSONResponse(
                    {"detail": "Forbidden: missing or cross-origin Origin header."},
                    status_code=403,
                )

            cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
            if not verify_session_token(cookie_val, expected_token):
                # A browser page opened before a server restart holds a stale cookie.
                # Origin is already verified as local, so for plain form posts send the
                # user back to the dashboard with a fresh cookie instead of a raw 403.
                accept = request.headers.get("accept", "")
                is_form_nav = (
                    "text/html" in accept
                    and not request.headers.get("hx-request")
                    and "application/json" not in request.headers.get("content-type", "")
                )
                if is_form_nav:
                    redirect = RedirectResponse(
                        url="/?tk=error&toast=Session+refreshed+after+a+server+restart+%E2%80%94+please+retry+that+action.",
                        status_code=303,
                    )
                    redirect.set_cookie(
                        key=SESSION_COOKIE_NAME,
                        value=expected_token,
                        httponly=True,
                        samesite="strict",
                        secure=False,
                        path="/",
                    )
                    return redirect
                return JSONResponse(
                    {"detail": "Forbidden: missing or invalid local session cookie."},
                    status_code=403,
                )

        response = await call_next(request)

        if request.method.upper() in ("GET", "HEAD"):
            cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
            if not verify_session_token(cookie_val, expected_token):
                response.set_cookie(
                    key=SESSION_COOKIE_NAME,
                    value=expected_token,
                    httponly=True,
                    samesite="strict",
                    secure=False,
                    path="/",
                )
        return response

    @app.exception_handler(ServiceError)
    async def handle_service_error(request: Request, exc: ServiceError) -> Response:
        status_code = 400
        if isinstance(exc, NotFoundError):
            status_code = 404
        elif isinstance(exc, SecurityViolationError):
            status_code = 403
        elif isinstance(exc, ConflictError):
            status_code = 409
        elif isinstance(exc, ValidationError):
            status_code = 400
        return JSONResponse({"detail": str(exc)}, status_code=status_code)

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    def dashboard(
        request: Request,
        conn: sqlite3.Connection = Depends(get_db),
        cfg: Settings = Depends(get_settings),
    ) -> Response:
        ctx = build_dashboard_context(conn, cfg)
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context=ctx,
        )

    @app.get("/briefing")
    def get_briefing(
        request: Request,
        project_id: int | None = None,
        conn: sqlite3.Connection = Depends(get_db),
        cfg: Settings = Depends(get_settings),
    ) -> Response:
        from dataclasses import asdict

        from app.services.briefing import BriefingService
        from app.services.projects import ProjectService

        resolved_id = project_id
        if resolved_id is None:
            focused = ProjectService(conn, cfg).get_focused_project()
            if focused is None:
                raise NotFoundError("No focused project selected.")
            resolved_id = focused.id

        briefing = BriefingService(conn, cfg).build_briefing(resolved_id)
        if request.headers.get("HX-Request", "").lower() == "true":
            return templates.TemplateResponse(
                request=request,
                name="partials/briefing.html",
                context={"briefing": briefing, "focused_project": briefing.project},
            )
        return JSONResponse(asdict(briefing))

    app.include_router(routes_projects.router)
    app.include_router(routes_settings.router)
    app.include_router(routes_work_items.router)
    app.include_router(routes_runs.router)
    app.include_router(routes_approvals.router)
    app.include_router(routes_handoffs.router)
    app.include_router(routes_tasks.router)
    app.include_router(routes_a2a.router)
    app.include_router(routes_agentic.router)

    return app
