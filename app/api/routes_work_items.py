"""Work-item CRUD, lifecycle transition, event history, and worktree routes."""

from __future__ import annotations

from dataclasses import asdict
import sqlite3

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse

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
from app.models import (
    ActorType,
    ExecutionMode,
    RunStatus,
    WorkflowType,
    WorkItemKind,
    WorkItemStatus,
)
from app.services import ValidationError
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.tasks import TaskService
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

    pre_plan = str(data.get("pre_plan", "")).lower() in ("1", "true", "yes")
    if pre_plan and item.kind in (WorkItemKind.FEATURE, WorkItemKind.BUG, WorkItemKind.REFACTOR):
        svc.transition_status(
            item.id,
            WorkItemStatus.PLANNING,
            actor=ActorType.HUMAN,
            reason="Pre-planning requested upon client intake",
        )
        proj = ProjectService(conn, settings).get_project(item.project_id)
        repo_path = str(settings.resolve_repo_path(proj.repo_path))
        adapter_name = proj.preferred_adapter or "antigravity"

        plan_prompt = (
            f"Analyze the codebase context and propose a structured implementation plan with clear steps for work item #{item.id}: {item.title}.\n"
            f"Client Specification / Requirements:\n{item.description or 'No extra details provided'}\n\n"
            "Break down the implementation into clear, logical steps using the propose_plan tool. Do NOT modify any code files."
        )

        worker = getattr(request.app.state, "worker", None)
        has_worker = worker is not None and getattr(worker, "_running", False)

        runs_svc = RunService(
            conn,
            trace_payload_max_bytes=settings.trace_payload_max_bytes,
            settings=settings,
        )
        run = runs_svc.create_run(
            project_id=item.project_id,
            work_item_id=item.id,
            workflow_type=WorkflowType.PLAN,
            execution_mode=ExecutionMode.READ_ONLY,
            adapter_name=adapter_name,
            working_directory=repo_path,
            prompt_text=plan_prompt,
            start_immediately=not has_worker,
        )

        if has_worker:
            worker.notify()
        else:
            from app.api.routes_runs import build_adapter_for_run

            adapter = build_adapter_for_run(adapter_name, settings, run.id)
            runs_svc.execute_with_adapter(run.id, adapter)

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
        if wi.status in (WorkItemStatus.BACKLOG, WorkItemStatus.PLANNING, WorkItemStatus.DONE, WorkItemStatus.ABANDONED):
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

    raw_prompt = str(data.get("prompt_text", "")).strip()
    if not raw_prompt:
        tasks = TaskService(conn).list_tasks(wi.project_id, work_item_id=wi.id)
        if tasks:
            steps = "\n".join(f"- {t.title}" + (f": {t.description}" if t.description else "") for t in tasks)
            prompt_text = f"Implement #{wi.id}: {wi.title}\n\nTasks:\n{steps}\n\nExecute the code changes and test."
        elif wi.description:
            prompt_text = f"Implement #{wi.id}: {wi.title}\n\nGoal: {wi.description}"
        else:
            prompt_text = f"Implement #{wi.id}: {wi.title}"
    else:
        prompt_text = raw_prompt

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


@router.get("/{work_item_id}/review-diff")
def get_work_item_review_diff(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.worktrees import WorktreeService

    wt_svc = WorktreeService(conn, settings)
    data = wt_svc.get_worktree_diff(work_item_id)
    if is_htmx(request):
        return templates.TemplateResponse(
            request=request,
            name="partials/work_item_diff.html",
            context={
                "request": request,
                "diff_data": data,
                "wi_id": work_item_id,
            },
        )
    return JSONResponse(
        {
            "work_item_id": data["work_item_id"],
            "title": data["title"],
            "branch_name": data["branch_name"],
            "default_branch": data["default_branch"],
            "ahead_commits": data["review"].ahead_commits,
            "is_clean": data["review"].is_clean,
            "dirty_files": data["review"].dirty_files,
            "has_potential_conflicts": data["review"].has_potential_conflicts,
            "can_merge": data["can_merge"],
            "branch_diff": data["branch_diff"],
            "uncommitted_diff": data["uncommitted_diff"],
        }
    )


@router.post("/{work_item_id}/run-tests")
async def run_worktree_tests_endpoint(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.worktrees import WorktreeService

    custom_command: str | None = None
    if "application/json" in request.headers.get("Content-Type", ""):
        payload = await request.json()
        custom_command = payload.get("custom_command")
    else:
        form = await request.form()
        custom_command = str(form.get("custom_command", "")).strip() or None

    wt_svc = WorktreeService(conn, settings)
    result = wt_svc.run_worktree_tests(work_item_id, custom_command=custom_command)

    if is_htmx(request):
        data = wt_svc.get_worktree_diff(work_item_id)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_item_diff.html",
            context={
                "request": request,
                "diff_data": data,
                "wi_id": work_item_id,
            },
        )
    return JSONResponse(result)


@router.post("/{work_item_id}/merge")
async def merge_work_item(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.worktrees import WorktreeService

    if "application/json" in request.headers.get("Content-Type", ""):
        payload = await request.json()
    else:
        form = await request.form()
        payload = dict(form)

    actor = str(payload.get("actor", ActorType.HUMAN))
    commit_msg = str(payload.get("commit_message", "")).strip() or None

    wt_svc = WorktreeService(conn, settings)
    item = WorkItemService(conn).get_work_item(work_item_id)
    if item.status == WorkItemStatus.DONE:
        if is_htmx(request):
            ctx = build_dashboard_context(conn, settings)
            return templates.TemplateResponse(
                request=request,
                name="partials/work_items.html",
                context=ctx,
            )
        if wants_json(request):
            return JSONResponse({"status": "DONE", "work_item_id": work_item_id, "already_merged": True})
        return RedirectResponse(url="/", status_code=303)

    result = wt_svc.merge_and_cleanup_worktree(
        work_item_id,
        actor=actor,
        commit_message=commit_msg,
    )

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_items.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(result)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{work_item_id}/propose-plan")
async def propose_plan_for_work_item(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Trigger a read-only agent run to produce a structured plan proposal for the work item."""
    wi_svc = WorkItemService(conn)
    wi = wi_svc.get_work_item(work_item_id)
    if wi.status == WorkItemStatus.BACKLOG:
        wi = wi_svc.transition_status(
            wi.id, WorkItemStatus.PLANNING, actor=ActorType.HUMAN, reason="Planning initiated"
        )

    proj = ProjectService(conn, settings).get_project(wi.project_id)
    repo_path = str(settings.resolve_repo_path(proj.repo_path))
    adapter_name = proj.preferred_adapter or "antigravity"

    plan_prompt = (
        f"Analyze the codebase context and propose a structured implementation plan with clear steps for work item #{wi.id}: {wi.title}.\n"
        f"Description: {wi.description or 'No extra details provided'}\n"
        "Break down the implementation into clear, logical steps using the propose_plan tool."
    )

    worker = getattr(request.app.state, "worker", None)
    has_worker = worker is not None and getattr(worker, "_running", False)

    runs_svc = RunService(
        conn,
        trace_payload_max_bytes=settings.trace_payload_max_bytes,
        settings=settings,
    )
    run = runs_svc.create_run(
        project_id=wi.project_id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.PLAN,
        execution_mode=ExecutionMode.READ_ONLY,
        adapter_name=adapter_name,
        working_directory=repo_path,
        prompt_text=plan_prompt,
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


@router.post("/{work_item_id}/implement-plan")
async def implement_plan_for_work_item(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Transition work item to IN_PROGRESS, ensure worktree, and launch WORKSPACE_WRITE run with approved plan steps."""
    import json
    from app.api.routes_runs import build_adapter_for_run
    from app.models import SessionKind
    from app.services.approvals import ApprovalService
    from app.services.sessions import SessionService
    from app.services.tasks import TaskService
    from app.services.worktrees import WorktreeService

    wi_svc = WorkItemService(conn)
    wi = wi_svc.get_work_item(work_item_id)

    # 1. Look for approved tasks / plan for this work item
    tasks_svc = TaskService(conn)
    tasks = tasks_svc.list_tasks(wi.project_id, work_item_id=wi.id)

    raw_approvals = ApprovalService(conn, vault_root=settings.vault_root).list_approvals(wi.project_id)
    approved_plan = next(
        (
            a
            for a in raw_approvals
            if a.work_item_id == wi.id
            and a.proposal_type == "propose_plan"
            and a.status == "APPROVED"
        ),
        None,
    )

    plan_steps_text = ""
    if tasks:
        plan_steps_text = "\n".join(
            f"- {t.title}" + (f": {t.description}" if t.description else "") for t in tasks
        )
    elif approved_plan:
        try:
            payload = json.loads(approved_plan.payload_json)
            steps = payload.get("steps") or payload.get("tasks") or []
            plan_steps_text = "\n".join(
                f"- {s.get('title', str(s))}"
                + (
                    f": {s.get('description')}"
                    if isinstance(s, dict) and s.get("description")
                    else ""
                )
                if isinstance(s, dict)
                else f"- {s}"
                for s in steps
            )
        except Exception:
            pass

    if not plan_steps_text:
        plan_steps_text = wi.description or wi.title

    # 2. Advance state machine to IN_PROGRESS
    if wi.status in (WorkItemStatus.BACKLOG, WorkItemStatus.PLANNING, WorkItemStatus.DONE, WorkItemStatus.ABANDONED):
        wi = wi_svc.transition_status(
            wi.id,
            WorkItemStatus.READY,
            actor=ActorType.HUMAN,
            reason="Plan approved, ready to implement",
        )
    if wi.status == WorkItemStatus.READY:
        wi = wi_svc.transition_status(
            wi.id,
            WorkItemStatus.IN_PROGRESS,
            actor=ActorType.HUMAN,
            reason="Implementation started",
        )

    # 3. Ensure worktree
    from app.services.worktrees import WorktreeService

    wt_svc = WorktreeService(conn, settings)
    wi = wt_svc.ensure_worktree(wi.id)

    # 4. Start coding session if needed
    proj = ProjectService(conn, settings).get_project(wi.project_id)
    adapter_name = proj.preferred_adapter or "antigravity"

    sess_svc = SessionService(conn, settings=settings)
    active_sess = sess_svc._repo.get_active_coding_for_work_item(wi.id)
    if active_sess is None:
        sess_svc.start_session(
            project_id=wi.project_id,
            work_item_id=wi.id,
            session_kind=SessionKind.CODING,
            adapter_name=adapter_name,
            working_directory=wi.worktree_path or "",
        )

    # 5. Build prompt and launch run
    prompt = (
        f"Implement the approved plan for #{wi.id}: {wi.title}\n\n"
        f"Approved Steps:\n{plan_steps_text}\n\n"
        "Make the necessary code changes inside the isolated worktree. Follow project conventions and test your changes."
    )

    worker = getattr(request.app.state, "worker", None)
    has_worker = worker is not None and getattr(worker, "_running", False)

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
        working_directory=wi.worktree_path or "",
        prompt_text=prompt,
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


@router.post("/{work_item_id}/sync-main")
def sync_worktree_main(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.worktrees import WorktreeService

    wt_svc = WorktreeService(conn, settings)
    result = wt_svc.sync_worktree_with_main(work_item_id)

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_items.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(result)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{work_item_id}/abort-sync")
def abort_worktree_sync(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.worktrees import WorktreeService

    wt_svc = WorktreeService(conn, settings)
    result = wt_svc.abort_worktree_sync(work_item_id)

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_items.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(result)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{work_item_id}/resolve-conflict")
async def resolve_worktree_conflict(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Resolve a conflicted file in the worktree ('ours' or 'theirs')."""
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)

    file_path = str(data.get("file_path", "")).strip()
    resolution = str(data.get("resolution", "")).strip().lower()

    from app.services.worktrees import WorktreeService

    wt_svc = WorktreeService(conn, settings)
    result = wt_svc.resolve_worktree_file_conflict(
        work_item_id,
        file_path=file_path,
        resolution=resolution,
        actor=ActorType.HUMAN,
    )

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        diff_data = wt_svc.get_worktree_diff(work_item_id)
        ctx["diff_data"] = diff_data
        ctx["wi"] = WorkItemService(conn).get_work_item(work_item_id)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_item_diff.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(result)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{work_item_id}/pin-file")
async def pin_file_to_work_item(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Pin a key file to the work item for enriched context packing."""
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)

    file_path = str(data.get("file_path", "")).strip()
    wi_svc = WorkItemService(conn)
    updated = wi_svc.pin_file(work_item_id, file_path)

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


@router.post("/{work_item_id}/unpin-file")
async def unpin_file_from_work_item(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Unpin a file from the work item."""
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)

    file_path = str(data.get("file_path", "")).strip()
    wi_svc = WorkItemService(conn)
    updated = wi_svc.unpin_file(work_item_id, file_path)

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


@router.post("/{work_item_id}/push-remote")
async def push_worktree_to_remote(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Human-authorized safe push of worktree branch to remote."""
    from app.services.worktrees import WorktreeService

    remote = "origin"
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
        remote = str(data.get("remote", "origin")).strip() or "origin"
    else:
        form = await request.form()
        remote = str(form.get("remote", "origin")).strip() or "origin"

    wt_svc = WorktreeService(conn, settings)
    result = wt_svc.push_worktree_branch(work_item_id, remote=remote, actor=ActorType.HUMAN)

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_items.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(result)
    return RedirectResponse(url="/", status_code=303)



@router.post("/{work_item_id}/fetch-remote")
def fetch_remote_for_work_item(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Fetch remote updates from origin."""
    from app.services.worktrees import WorktreeService

    wi = WorkItemService(conn).get_work_item(work_item_id)
    wt_svc = WorktreeService(conn, settings)
    result = wt_svc.fetch_remote(wi.project_id)

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_items.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(result)
    return RedirectResponse(url="/", status_code=303)


# --- Dependency & Vulnerability Scanner ---
@router.post("/{work_item_id}/audit-dependencies")
async def audit_worktree_dependencies_endpoint(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.worktrees import WorktreeService

    wt_svc = WorktreeService(conn, settings)
    result = wt_svc.audit_worktree_dependencies(work_item_id)

    if is_htmx(request):
        data = wt_svc.get_worktree_diff(work_item_id)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_item_diff.html",
            context={
                "request": request,
                "diff_data": data,
                "wi_id": work_item_id,
            },
        )
    return JSONResponse(result)


# --- Inline PR Review Comments & 1-Click Fix Dispatch ---
@router.post("/{work_item_id}/comments")
async def add_review_comment_endpoint(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.pr_comments import PRCommentService
    from app.services.worktrees import WorktreeService

    if "application/json" in request.headers.get("Content-Type", ""):
        payload = await request.json()
    else:
        form = await request.form()
        payload = dict(form)

    file_path = str(payload.get("file_path", "")).strip()
    line_number = int(payload.get("line_number", 0))
    comment_text = str(payload.get("comment_text", "")).strip()
    diff_side = str(payload.get("diff_side", "new")).strip()

    svc = PRCommentService(conn)
    comment = svc.add_comment(
        work_item_id=work_item_id,
        file_path=file_path,
        line_number=line_number,
        comment_text=comment_text,
        diff_side=diff_side,
    )

    if is_htmx(request):
        wt_svc = WorktreeService(conn, settings)
        data = wt_svc.get_worktree_diff(work_item_id)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_item_diff.html",
            context={
                "request": request,
                "diff_data": data,
                "wi_id": work_item_id,
            },
        )
    return JSONResponse(asdict(comment), status_code=201)


@router.get("/{work_item_id}/comments")
def list_review_comments_endpoint(
    work_item_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    from app.services.pr_comments import PRCommentService

    svc = PRCommentService(conn)
    comments = svc.list_comments(work_item_id)
    return JSONResponse([asdict(c) for c in comments])


@router.api_route("/{work_item_id}/comments/{comment_id}/delete", methods=["POST", "DELETE"])
@router.delete("/{work_item_id}/comments/{comment_id}")
async def delete_review_comment_endpoint(
    work_item_id: int,
    comment_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.pr_comments import PRCommentService
    from app.services.worktrees import WorktreeService

    svc = PRCommentService(conn)
    svc.delete_comment(comment_id)

    if is_htmx(request):
        wt_svc = WorktreeService(conn, settings)
        data = wt_svc.get_worktree_diff(work_item_id)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_item_diff.html",
            context={
                "request": request,
                "diff_data": data,
                "wi_id": work_item_id,
            },
        )
    return JSONResponse({"deleted": True, "comment_id": comment_id})


@router.post("/{work_item_id}/dispatch-comments")
async def dispatch_review_comments_endpoint(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.api.routes_runs import build_adapter_for_run
    from app.models import SessionKind
    from app.services.pr_comments import PRCommentService
    from app.services.sessions import SessionService
    from app.services.worktrees import WorktreeService

    svc = PRCommentService(conn)
    prompt_text = svc.format_review_comments_prompt(work_item_id)
    if not prompt_text:
        prompt_text = f"Review and address changes in work item #{work_item_id}."

    wi_svc = WorkItemService(conn)
    wi = wi_svc.get_work_item(work_item_id)
    project = ProjectService(conn, settings).get_project(wi.project_id)
    adapter_name = project.preferred_adapter or "noop"

    if wi.kind in (WorkItemKind.FEATURE, WorkItemKind.BUG, WorkItemKind.REFACTOR):
        if wi.status in (WorkItemStatus.BACKLOG, WorkItemStatus.PLANNING, WorkItemStatus.DONE, WorkItemStatus.ABANDONED):
            wi = wi_svc.transition_status(wi.id, WorkItemStatus.READY, actor=ActorType.HUMAN)
        if wi.status == WorkItemStatus.READY:
            wi = wi_svc.transition_status(wi.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)
        wi = WorktreeService(conn, settings).ensure_worktree(wi.id)

        sess_svc = SessionService(conn, settings=settings)
        active_sess = sess_svc._repo.get_active_coding_for_work_item(wi.id)
        if active_sess is None:
            sess_svc.start_session(
                project_id=wi.project_id,
                work_item_id=wi.id,
                session_kind=SessionKind.CODING,
                adapter_name=adapter_name,
                working_directory=wi.worktree_path or "",
            )

    worker = getattr(request.app.state, "worker", None)
    has_worker = worker is not None and getattr(worker, "_running", False)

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

    # Clear comments once successfully dispatched
    cleared = svc.clear_comments(work_item_id)

    if is_htmx(request):
        wt_svc = WorktreeService(conn, settings)
        data = wt_svc.get_worktree_diff(work_item_id)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_item_diff.html",
            context={
                "request": request,
                "diff_data": data,
                "wi_id": work_item_id,
            },
        )
    return JSONResponse(
        {
            "dispatched_comments_count": cleared,
            "run_id": executed.id,
            "status": str(executed.status),
            "prompt_text": prompt_text,
        },
        status_code=201,
    )


# --- Automated Test Runner & Fix Remediation ---
@router.post("/{work_item_id}/run-tests")
async def run_worktree_tests_endpoint(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.worktrees import WorktreeService

    custom_command: str | None = None
    if "application/json" in request.headers.get("Content-Type", ""):
        payload = await request.json()
        custom_command = payload.get("custom_command")
    else:
        form = await request.form()
        custom_command = str(form.get("custom_command", "")).strip() or None

    wt_svc = WorktreeService(conn, settings)
    result = wt_svc.run_worktree_tests(work_item_id, custom_command=custom_command)

    if is_htmx(request):
        data = wt_svc.get_worktree_diff(work_item_id)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_item_diff.html",
            context={
                "request": request,
                "diff_data": data,
                "wi_id": work_item_id,
            },
        )
    return JSONResponse(result)


@router.post("/{work_item_id}/fix-tests")
async def fix_worktree_tests_endpoint(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.api.routes_runs import build_adapter_for_run
    from app.services.worktrees import _WORKTREE_TEST_CACHE, WorktreeService

    last_test = _WORKTREE_TEST_CACHE.get(work_item_id)
    output_snippet = last_test["output"] if last_test else "Tests failed in worktree."
    command_str = last_test["command"] if last_test else "test runner"

    wi_svc = WorkItemService(conn)
    wi = wi_svc.get_work_item(work_item_id)
    project = ProjectService(conn, settings).get_project(wi.project_id)
    adapter_name = project.preferred_adapter or "noop"

    prompt = (
        f"Automated test runner failed on work item #{wi.id}: {wi.title}.\n"
        f"Command: {command_str}\n\n"
        f"Failure output:\n{output_snippet}\n\n"
        "Inspect the code in the isolated worktree, locate the bug, make the required fixes, and verify that the tests pass."
    )

    worker = getattr(request.app.state, "worker", None)
    has_worker = worker is not None and getattr(worker, "_running", False)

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
        prompt_text=prompt,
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


# --- Worktree Safety Net: Undo & Discard Changes ---
@router.post("/{work_item_id}/discard-changes")
def discard_worktree_changes_endpoint(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.worktrees import WorktreeService

    wt_svc = WorktreeService(conn, settings)
    result = wt_svc.discard_worktree_uncommitted(work_item_id)

    if is_htmx(request):
        data = wt_svc.get_worktree_diff(work_item_id)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_item_diff.html",
            context={
                "request": request,
                "diff_data": data,
                "wi_id": work_item_id,
            },
        )
    return JSONResponse(result)


@router.post("/{work_item_id}/undo-commit")
def undo_worktree_commit_endpoint(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.worktrees import WorktreeService

    wt_svc = WorktreeService(conn, settings)
    result = wt_svc.undo_last_worktree_commit(work_item_id)

    if is_htmx(request):
        data = wt_svc.get_worktree_diff(work_item_id)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_item_diff.html",
            context={
                "request": request,
                "diff_data": data,
                "wi_id": work_item_id,
            },
        )
    return JSONResponse(result)


# --- Granular Step-by-Step Task Execution ---
@router.post("/{work_item_id}/tasks/{task_id}/run")
async def run_single_task_step(
    work_item_id: int,
    task_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.api.routes_runs import build_adapter_for_run
    from app.models import SessionKind, TaskStatus
    from app.services.sessions import SessionService
    from app.services.tasks import TaskService
    from app.services.worktrees import WorktreeService

    task_svc = TaskService(conn)
    task = task_svc.get_task(task_id)
    task_svc.update_task_status(task_id, TaskStatus.IN_PROGRESS)

    wi_svc = WorkItemService(conn)
    wi = wi_svc.get_work_item(work_item_id)
    project = ProjectService(conn, settings).get_project(wi.project_id)
    adapter_name = project.preferred_adapter or "noop"

    if wi.status in (WorkItemStatus.BACKLOG, WorkItemStatus.PLANNING, WorkItemStatus.DONE, WorkItemStatus.ABANDONED):
        wi = wi_svc.transition_status(wi.id, WorkItemStatus.READY, actor=ActorType.HUMAN)
    if wi.status == WorkItemStatus.READY:
        wi = wi_svc.transition_status(wi.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)
    wi = WorktreeService(conn, settings).ensure_worktree(wi.id)

    sess_svc = SessionService(conn, settings=settings)
    active_sess = sess_svc._repo.get_active_coding_for_work_item(wi.id)
    if active_sess is None:
        sess_svc.start_session(
            project_id=wi.project_id,
            work_item_id=wi.id,
            session_kind=SessionKind.CODING,
            adapter_name=adapter_name,
            working_directory=wi.worktree_path or "",
        )

    prompt = (
        f"Execute Task #{task.id}: {task.title}\n"
        f"{('Description: ' + task.description) if task.description else ''}\n\n"
        f"Work Item #{wi.id}: {wi.title}\n"
        "Implement ONLY the changes required for this specific step inside the isolated Git worktree. Test your work."
    )

    worker = getattr(request.app.state, "worker", None)
    has_worker = worker is not None and getattr(worker, "_running", False)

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
        prompt_text=prompt,
        start_immediately=not has_worker,
    )
    if has_worker:
        worker.notify()
        executed = run
    else:
        adapter = build_adapter_for_run(adapter_name, settings, run.id)
        executed = runs_svc.execute_with_adapter(run.id, adapter)
        if executed.status == RunStatus.COMPLETED:
            task_svc.update_task_status(task_id, TaskStatus.DONE)
        elif executed.status in (RunStatus.FAILED, RunStatus.CANCELLED):
            task_svc.update_task_status(task_id, TaskStatus.OPEN)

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


@router.get("/{work_item_id}/test-stream")
def stream_work_item_tests(
    work_item_id: int,
    request: Request,
    command: str | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> StreamingResponse:
    from app.services.worktrees import WorktreeService

    wt_svc = WorktreeService(conn, settings)
    gen = wt_svc.stream_worktree_tests(work_item_id, custom_command=command)
    return StreamingResponse(
        gen,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{work_item_id}/archive-worktree")
def archive_work_item_worktree(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.worktrees import WorktreeService

    wt_svc = WorktreeService(conn, settings)
    result = wt_svc.archive_worktree(work_item_id, actor=ActorType.HUMAN)

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/work_items.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(result, status_code=200)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{work_item_id}/resolve-conflicts")
def resolve_conflicts_with_agent(
    work_item_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.agents import build_adapter_for_run
    from app.services.worktrees import WorktreeService

    wt_svc = WorktreeService(conn, settings)
    diff_data = wt_svc.get_worktree_diff(work_item_id)
    wi_svc = WorkItemService(conn)
    wi = wi_svc.get_work_item(work_item_id)
    proj = ProjectService(conn, settings).get_project(wi.project_id)
    adapter_name = proj.preferred_adapter or "noop"

    conflicted_files = diff_data.get("conflicted_files") or diff_data.get("potential_conflicted_files") or []
    files_str = ", ".join(conflicted_files) if conflicted_files else "all affected files"

    prompt = (
        f"Resolve merge conflicts between branch '{diff_data['branch_name']}' and upstream '{diff_data['default_branch']}'.\n"
        f"Conflicting files: {files_str}\n\n"
        "Instructions:\n"
        "1. Open each conflicting file in the worktree.\n"
        "2. Inspect the conflict markers (<<<<<<<, =======, >>>>>>>).\n"
        "3. Carefully resolve conflicts by preserving both features, keeping required imports and logic.\n"
        "4. Remove all conflict markers.\n"
        "5. Verify that the project builds cleanly and all tests pass.\n"
        "6. Commit the resolved changes."
    )

    worker = getattr(request.app.state, "worker", None)
    has_worker = worker is not None and getattr(worker, "_running", False)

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
        prompt_text=prompt,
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






