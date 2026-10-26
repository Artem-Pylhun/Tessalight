"""Project registry and focus routes."""

from __future__ import annotations

from dataclasses import asdict
import sqlite3

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from app.api.deps import (
    build_dashboard_context,
    get_db,
    get_settings,
    is_htmx,
    templates,
    wants_json,
)
from app.config import Settings
from app.services.projects import ProjectService

router = APIRouter(prefix="/projects", tags=["projects"])


@router.get("")
def list_projects(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    svc = ProjectService(conn, settings)
    projects = svc.list_projects()
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/projects.html",
            context=ctx,
        )
    return JSONResponse([asdict(p) for p in projects])


@router.post("")
async def create_project(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)

    raw_focus = data.get("focus", False)
    focus_flag = (
        raw_focus.strip().lower() in ("1", "true", "yes", "on")
        if isinstance(raw_focus, str)
        else bool(raw_focus)
    )

    svc = ProjectService(conn, settings)
    project = svc.register_project(
        name=str(data.get("name", "")),
        repo_path=str(data.get("repo_path", "")),
        alias=str(data["alias"]) if data.get("alias") else None,
        obsidian_path=str(data.get("obsidian_path", "")),
        preferred_adapter=str(data.get("preferred_adapter", "noop")),
        default_branch=str(data.get("default_branch", "main")),
        test_command=str(data.get("test_command", "")),
        focus=focus_flag,
    )

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/projects.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(project), status_code=201)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{project_id}/focus")
def focus_project(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    svc = ProjectService(conn, settings)
    focused = svc.focus_project(project_id)

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(focused))
    return RedirectResponse(url="/", status_code=303)


@router.post("/{project_id}/adapter")
async def update_project_adapter(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)

    adapter_val = str(data.get("preferred_adapter", "")).strip()
    svc = ProjectService(conn, settings)
    updated = svc.update_project(project_id, preferred_adapter=adapter_val)

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/projects.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(updated))
    return RedirectResponse(url="/", status_code=303)


@router.post("/{project_id}/seed-obsidian")
def seed_project_obsidian_docs(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    created_ids = ProjectService(conn, settings).seed_obsidian_docs_proposals(project_id)
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/approvals.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse({"approval_ids": created_ids, "count": len(created_ids)}, status_code=201)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{project_id}/scan")
def scan_project_codebase(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    topology, created_ids = ProjectService(conn, settings).scan_and_propose_obsidian_docs(project_id)
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/approvals.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(
            {
                "project_name": topology.project_name,
                "summary": topology.summary_description,
                "primary_language": topology.primary_language,
                "components": [
                    {
                        "name": c.name,
                        "type": str(c.component_type),
                        "language": c.language,
                        "framework": c.framework,
                        "ports": list(c.ports),
                        "start_command": c.start_command,
                    }
                    for c in topology.components
                ],
                "detected_ports": list(topology.detected_ports),
                "approval_ids": created_ids,
            },
            status_code=201,
        )
    return RedirectResponse(url="/", status_code=303)
