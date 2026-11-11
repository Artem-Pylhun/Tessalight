"""Approval queue listing, proposal submission, and atomic approve/reject routes."""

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
    return_url,
    templates,
    wants_json,
)
from app.config import Settings
from app.services import ValidationError
from app.services.approvals import ApprovalService
from app.services.projects import ProjectService

router = APIRouter(prefix="/approvals", tags=["approvals"])


@router.get("")
def list_approvals(
    request: Request,
    project_id: int | None = None,
    status: str | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    resolved_project_id = project_id
    if resolved_project_id is None:
        focused = ProjectService(conn, settings).get_focused_project()
        if focused is None:
            return JSONResponse([])
        resolved_project_id = focused.id

    approvals = ApprovalService(
        conn,
        max_payload_bytes=settings.trace_payload_max_bytes,
        vault_root=settings.vault_root,
    ).list_approvals(resolved_project_id, status=status)
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/approvals.html",
            context=ctx,
        )
    return JSONResponse([asdict(a) for a in approvals])


@router.post("")
async def create_proposal(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    if "application/json" not in request.headers.get("Content-Type", ""):
        raise ValidationError("Proposal submission expects application/json.")
    data = await request.json()

    raw_project_id = data.get("project_id")
    if raw_project_id:
        project_id = int(str(raw_project_id))
    else:
        focused = ProjectService(conn, settings).get_focused_project()
        if focused is None:
            raise ValidationError("No focused project selected; specify project_id.")
        project_id = focused.id

    approval = ApprovalService(
        conn,
        max_payload_bytes=settings.trace_payload_max_bytes,
        vault_root=settings.vault_root,
    ).propose(
        project_id=project_id,
        proposal_type=str(data.get("proposal_type", "")),
        payload=data.get("payload", {}),
        work_item_id=int(data["work_item_id"]) if data.get("work_item_id") else None,
        run_id=int(data["run_id"]) if data.get("run_id") else None,
    )
    return JSONResponse(asdict(approval), status_code=201)


@router.post("/{approval_id}/approve")
async def approve_proposal(
    approval_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    reviewer_note = ""
    edited_content = None
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
        reviewer_note = str(data.get("reviewer_note", ""))
        if "edited_content" in data:
            edited_content = str(data["edited_content"])
    else:
        form = await request.form()
        reviewer_note = str(form.get("reviewer_note", ""))
        if "edited_content" in form and str(form.get("edited_content", "")).strip():
            edited_content = str(form["edited_content"])

    approved = ApprovalService(
        conn,
        max_payload_bytes=settings.trace_payload_max_bytes,
        vault_root=settings.vault_root,
    ).approve(
        approval_id,
        reviewer_note=reviewer_note,
        edited_content=edited_content,
    )

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/approvals.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(approved))
    return RedirectResponse(url=await return_url(request), status_code=303)


@router.post("/{approval_id}/reject")
async def reject_proposal(
    approval_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    reviewer_note = ""
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
        reviewer_note = str(data.get("reviewer_note", ""))
    else:
        form = await request.form()
        reviewer_note = str(form.get("reviewer_note", ""))

    rejected = ApprovalService(
        conn,
        max_payload_bytes=settings.trace_payload_max_bytes,
        vault_root=settings.vault_root,
    ).reject(approval_id, reviewer_note=reviewer_note)

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/approvals.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(rejected))
    return RedirectResponse(url=await return_url(request), status_code=303)
