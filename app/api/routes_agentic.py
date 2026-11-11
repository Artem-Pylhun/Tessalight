"""Human-triggered agentic actions: agent diff review, reflect & replan, research fan-out, workflow graph.

Every action only enqueues READ_ONLY runs on the worker queue (never executed in the request
thread) or creates PENDING proposals that a human must approve. POST routes are covered by the
global Host/Origin middleware in app.main.
"""

from __future__ import annotations

from dataclasses import asdict
import sqlite3

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from app.api.deps import get_db, get_settings, return_url, templates, wants_json
from app.config import Settings
from app.services import ValidationError
from app.services.projects import ProjectService
from app.services.router import RoleRouter
from app.services.step_controller import StepController
from app.services.work_items import WorkItemService
from app.services.workflow_graph import MAX_RESEARCH_FANOUT, WorkflowGraphService

router = APIRouter(tags=["agentic"])


def _notify_worker(request: Request) -> None:
    worker = getattr(request.app.state, "worker", None)
    if worker is not None and getattr(worker, "_running", False):
        worker.notify()


def _adapter_name(conn: sqlite3.Connection, settings: Settings, project_id: int) -> str:
    project = ProjectService(conn, settings).get_project(project_id)
    return project.preferred_adapter or "noop"


@router.post("/work-items/{work_item_id}/agent-review")
async def agent_review(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    wi = WorkItemService(conn).get_work_item(work_item_id)
    from app.api.deps import toast_url
    from app.services.worktrees import WorktreeService

    msg = ""
    try:
        review = WorktreeService(conn, settings).inspect_worktree_review(wi.id)
        if wi.worktree_path and review.is_clean and not review.diff_stat.strip():
            msg = f"Nothing to review: branch {review.branch_name} has no changes."
    except Exception:
        msg = ""  # no repo/worktree info: fall through to the router's own validation
    if msg:
        if wants_json(request):
            return JSONResponse({"detail": msg}, status_code=409)
        return RedirectResponse(url=toast_url(await return_url(request, "/"), msg, "warn"), status_code=303)
    run = RoleRouter(conn, settings).enqueue_agent_review(
        wi.id, adapter_name=_adapter_name(conn, settings, wi.project_id)
    )
    _notify_worker(request)
    if wants_json(request):
        return JSONResponse({"run_id": run.id, "status": str(run.status)}, status_code=202)
    return RedirectResponse(url=await return_url(request), status_code=303)


@router.post("/work-items/{work_item_id}/draft-summary")
async def draft_change_summary(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Optional, human-triggered: queue a READ_ONLY run that proposes an agent-written summary note."""
    from app.services.documentation import DocumentationService

    wi = WorkItemService(conn).get_work_item(work_item_id)
    run = DocumentationService(conn, settings).enqueue_agent_summary(
        wi.id, adapter_name=_adapter_name(conn, settings, wi.project_id)
    )
    _notify_worker(request)
    if wants_json(request):
        return JSONResponse({"run_id": run.id, "status": str(run.status)}, status_code=202)
    return RedirectResponse(url=await return_url(request), status_code=303)


@router.post("/work-items/{work_item_id}/reflect")
async def reflect(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    decision, approval = StepController(conn, settings).reflect_and_propose(work_item_id)
    if wants_json(request):
        return JSONResponse(
            {"decision": asdict(decision), "approval_id": approval.id if approval else None},
            status_code=201 if approval else 200,
        )
    return RedirectResponse(url=await return_url(request), status_code=303)


@router.post("/projects/{project_id}/research-fanout")
async def research_fanout(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        data = dict(await request.form())
    question = str(data.get("question", "")).strip()
    try:
        n = int(str(data.get("n") or MAX_RESEARCH_FANOUT))
        raw_wi = data.get("work_item_id")
        work_item_id = int(str(raw_wi)) if raw_wi else None
    except ValueError as exc:
        raise ValidationError("n and work_item_id must be integers.") from exc
    adapter_name = _adapter_name(conn, settings, project_id)
    runs = WorkflowGraphService(conn, settings).enqueue_research_fanout(
        project_id,
        question,
        n=n,
        adapter_name=adapter_name,
        work_item_id=work_item_id,
    )
    _notify_worker(request)
    if wants_json(request):
        return JSONResponse({"run_ids": [r.id for r in runs]}, status_code=202)
    return RedirectResponse(url=await return_url(request), status_code=303)


@router.get("/workflows/graph/{work_item_id}")
def workflow_graph(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    state = WorkflowGraphService(conn, settings).inspect_workflow_state(work_item_id)
    if wants_json(request):
        return JSONResponse(state)
    return templates.TemplateResponse(
        request=request,
        name="partials/workflow_graph.html",
        context={"graph": state},
    )
