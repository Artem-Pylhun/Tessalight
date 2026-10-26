"""FastAPI routes for generating end-session handoff proposals."""

from __future__ import annotations

from dataclasses import asdict
import sqlite3

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from app.api.deps import build_dashboard_context, get_db, get_settings, is_htmx, templates
from app.config import Settings
from app.services import ValidationError
from app.services.handoffs import HandoffService
from app.services.projects import ProjectService

router = APIRouter(tags=["handoffs"])


@router.post("/handoff")
@router.post("/work-items/{work_item_id}/handoff")
async def trigger_handoff(
    request: Request,
    work_item_id: int | None = None,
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

    raw_wi_id = work_item_id or data.get("work_item_id")
    resolved_wi_id = int(str(raw_wi_id)) if raw_wi_id else None

    raw_session_id = data.get("session_id")
    resolved_session_id = int(str(raw_session_id)) if raw_session_id else None

    blockers = data.get("blockers")
    next_steps = data.get("next_steps")
    findings = data.get("findings")
    decisions = data.get("decisions")
    custom_notes = str(data.get("notes") or data.get("custom_notes", ""))

    svc = HandoffService(conn, settings)
    result = svc.create_handoff(
        project_id=project_id,
        work_item_id=resolved_wi_id,
        session_id=resolved_session_id,
        blockers=blockers,
        next_steps=next_steps,
        findings=findings,
        decisions=decisions,
        custom_notes=custom_notes,
    )

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/approvals.html",
            context=ctx,
        )

    return JSONResponse(
        {
            "project_id": result.project_id,
            "work_item_id": result.work_item_id,
            "session_id": result.session_id,
            "run_id": result.run_id,
            "approval_id": result.handoff_approval.id,
            "note_rel_path": result.note_rel_path,
            "note_content": result.note_content,
        },
        status_code=201,
    )


@router.post("/handoffs/{approval_id}/sync-repo")
def sync_handoff_to_repo(
    approval_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Sync an approved handoff note into the Git repository docs/handoffs/ folder."""
    svc = HandoffService(conn, settings)
    synced_path = svc.sync_approved_handoff_to_repo(approval_id)

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/approvals.html",
            context=ctx,
        )

    return JSONResponse(
        {
            "approval_id": approval_id,
            "synced_file": str(synced_path),
            "status": "synced",
        }
    )
