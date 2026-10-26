"""Work-item CRUD, lifecycle transition, event history, and worktree routes."""

from __future__ import annotations

from dataclasses import asdict
import sqlite3

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from app.agents.noop import NoopAgentAdapter
from app.api.deps import (
    build_dashboard_context,
    get_db,
    get_settings,
    is_htmx,
    templates,
    wants_json,
)
from app.config import Settings
from app.models import ActorType, ExecutionMode, WorkflowType, WorkItemKind, WorkItemStatus
from app.services import ValidationError
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.work_items import WorkItemService

router = APIRouter(prefix="/work-items", tags=["work_items"])


@router.get("")
def list_work_items(
    request: Request,
    project_id: int | None = None,
    status: str | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    proj_svc = ProjectService(conn, settings)
    resolved_project_id = project_id
    if resolved_project_id is None:
        focused = proj_svc.get_focused_project()
        if focused is None:
            return JSONResponse([])
        resolved_project_id = focused.id

    items = WorkItemService(conn).list_work_items(resolved_project_id, status=status)
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_items.html",
            context=ctx,
        )
    return JSONResponse([asdict(i) for i in items])


@router.post("")
async def create_work_item(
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

    svc = WorkItemService(conn)
    item = svc.create_work_item(
        project_id=project_id,
        title=str(data.get("title", "")),
        description=str(data.get("description", "")),
        kind=str(data.get("kind", WorkItemKind.FEATURE)),
        actor=ActorType.HUMAN,
    )

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_items.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(item), status_code=201)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{work_item_id}/transition")
async def transition_work_item(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)

    to_status = str(data.get("to_status", ""))
    reason = str(data.get("reason", ""))
    # UI transitions are human-initiated; allow explicit actor override in API payloads to test guards
    actor = str(data.get("actor", ActorType.HUMAN))

    svc = WorkItemService(conn)
    updated = svc.transition_status(
        work_item_id,
        to_status,
        actor=actor,
        reason=reason,
    )

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_items.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(updated))
    return RedirectResponse(url="/", status_code=303)


@router.get("/{work_item_id}/events")
def list_work_item_events(
    work_item_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> JSONResponse:
    events = WorkItemService(conn).list_events(work_item_id)
    return JSONResponse([asdict(ev) for ev in events])


@router.post("/{work_item_id}/continue")
async def continue_work_item(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.api.routes_runs import build_adapter_for_run
    from app.models import SessionKind
    from app.services.sessions import SessionService
    from app.services.worktrees import WorktreeService

    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)

    wi_svc = WorkItemService(conn)
    wi = wi_svc.get_work_item(work_item_id)
    project = ProjectService(conn, settings).get_project(wi.project_id)
    adapter_name = str(data.get("adapter_name", "")).strip() or project.preferred_adapter or "noop"

    if wi.kind in (WorkItemKind.FEATURE, WorkItemKind.BUG, WorkItemKind.REFACTOR):
        if wi.status in (WorkItemStatus.BACKLOG, WorkItemStatus.PLANNING):
            wi = wi_svc.transition_status(wi.id, WorkItemStatus.READY, actor=ActorType.HUMAN)
        if wi.status == WorkItemStatus.READY:
            wi = wi_svc.transition_status(wi.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)
        wi = WorktreeService(conn, settings).ensure_worktree(wi.id)

        sess_svc = SessionService(conn, settings=settings)
        active_sess = sess_svc._repo.get_active_coding_for_work_item(wi.id)
        if active_sess is None:
            paused_row = conn.execute(
                """
                SELECT id FROM agent_sessions
                WHERE work_item_id = ? AND session_kind = 'CODING' AND status = 'PAUSED'
                ORDER BY id DESC LIMIT 1
                """,
                (wi.id,),
            ).fetchone()
            if paused_row is not None:
                sess_svc.resume_session(int(paused_row["id"]))
            else:
                sess_svc.start_session(
                    project_id=wi.project_id,
                    work_item_id=wi.id,
                    session_kind=SessionKind.CODING,
                    adapter_name=adapter_name,
                    working_directory=wi.worktree_path or "",
                )

    worker = getattr(request.app.state, "worker", None)
    has_worker = worker is not None and getattr(worker, "_running", False)

    prompt_text = str(data.get("prompt_text", "")).strip() or "Continue coding"
    runs_svc = RunService(
        conn,
        trace_payload_max_bytes=settings.trace_payload_max_bytes,
        settings=settings,
    )
    run = runs_svc.create_run(
        project_id=wi.project_id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        adapter_name=adapter_name,
        prompt_text=prompt_text,
        start_immediately=not has_worker,
    )
    if has_worker:
        worker.notify()
        executed = run
    else:
        adapter = build_adapter_for_run(adapter_name, settings, run.id)
        executed = runs_svc.execute_with_adapter(run.id, adapter)

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_items.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(executed), status_code=201)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{work_item_id}/worktree")
def create_work_item_worktree(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.worktrees import WorktreeService

    wt_svc = WorktreeService(conn, settings)
    updated = wt_svc.ensure_worktree(work_item_id)
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_items.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(updated))
    return RedirectResponse(url="/", status_code=303)
