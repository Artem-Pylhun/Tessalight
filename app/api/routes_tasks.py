"""Task checklist CRUD and status toggle routes."""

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
from app.models import TaskStatus
from app.services import ValidationError
from app.services.projects import ProjectService
from app.services.tasks import TaskService

router = APIRouter(prefix="/tasks", tags=["tasks"])


@router.get("")
def list_tasks(
    request: Request,
    project_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    resolved_project_id = project_id
    if resolved_project_id is None:
        focused = ProjectService(conn, settings).get_focused_project()
        if focused is None:
            return JSONResponse([])
        resolved_project_id = focused.id

    tasks = TaskService(conn).list_tasks(resolved_project_id)
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        target = request.headers.get("HX-Target", "")
        template_name = "partials/work_items.html" if "work-items" in target else "partials/tasks.html"
        return templates.TemplateResponse(
            request=request,
            name=template_name,
            context=ctx,
        )
    return JSONResponse([asdict(t) for t in tasks])


@router.post("")
async def create_task(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)

    raw_project_id = data.get("project_id")
    if raw_project_id:
        project_id = int(str(raw_project_id))
    else:
        focused = ProjectService(conn, settings).get_focused_project()
        if focused is None:
            raise ValidationError("No focused project selected; specify project_id.")
        project_id = focused.id

    task = TaskService(conn).create_task(
        project_id=project_id,
        title=str(data.get("title", "")),
        description=str(data.get("description", "")),
        work_item_id=int(str(data["work_item_id"])) if data.get("work_item_id") else None,
    )

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        target = request.headers.get("HX-Target", "")
        template_name = "partials/work_items.html" if "work-items" in target else "partials/tasks.html"
        return templates.TemplateResponse(
            request=request,
            name=template_name,
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(task), status_code=201)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{task_id}/toggle")
async def toggle_task(
    task_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    svc = TaskService(conn)
    cur = svc.get_task(task_id)
    next_status = TaskStatus.OPEN if cur.status == TaskStatus.DONE else TaskStatus.DONE
    updated = svc.update_task_status(task_id, next_status)

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        target = request.headers.get("HX-Target", "")
        source = request.query_params.get("source", "")
        if not source:
            try:
                form = await request.form()
                source = str(form.get("source_panel", ""))
            except Exception:
                pass
        template_name = "partials/work_items.html" if ("work-items" in target or source == "work-items") else "partials/tasks.html"
        return templates.TemplateResponse(
            request=request,
            name=template_name,
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(updated))
    return RedirectResponse(url="/", status_code=303)
