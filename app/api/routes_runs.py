"""Run creation, adapter execution, cancellation, and trace inspection routes."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
import json
from pathlib import Path
import queue
import sqlite3

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse

from app.agents.antigravity import AntigravityAgentAdapter
from app.agents.base import CodingAgentAdapter
from app.agents.hermes import HermesAgentAdapter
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
from app.models import ExecutionMode, RunStatus, WorkflowType
from app.services import ValidationError
from app.services.projects import ProjectService
from app.services.runs import GLOBAL_RUN_BROADCASTER, RunService

router = APIRouter(prefix="/runs", tags=["runs"])


def build_adapter_for_run(
    adapter_name: str,
    settings: Settings,
    run_id: int,
) -> CodingAgentAdapter:
    clean = adapter_name.strip().lower()
    if clean in ("antigravity", "agy"):
        return AntigravityAgentAdapter(
            binary_path=settings.agy_bin,
            model_name=settings.llm_model,
            effort=settings.agy_effort,
            vault_root=settings.vault_root,
            db_path=settings.db_path,
            run_id=run_id,
            timeout=getattr(settings, "run_timeout_seconds", 600),
        )
    if clean == "hermes":
        return HermesAgentAdapter(
            binary_path=settings.hermes_bin,
            model_name=settings.llm_model,
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            vault_root=settings.vault_root,
            db_path=settings.db_path,
            run_id=run_id,
        )
    return NoopAgentAdapter()


@router.get("")
def list_runs(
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

    runs = RunService(
        conn, trace_payload_max_bytes=settings.trace_payload_max_bytes
    ).list_runs(resolved_project_id)
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/runs.html",
            context=ctx,
        )
    return JSONResponse([asdict(r) for r in runs])


@router.post("")
async def create_and_run(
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

    workflow_type = str(data.get("workflow_type", WorkflowType.ASK))
    execution_mode = str(data.get("execution_mode", ExecutionMode.READ_ONLY))
    adapter_name = str(data.get("adapter_name", "noop")).strip() or "noop"
    prompt_text = str(data.get("prompt_text", ""))
    work_item_id = int(str(data["work_item_id"])) if data.get("work_item_id") else None
    working_directory = str(data.get("working_directory", ""))

    svc = RunService(
        conn,
        trace_payload_max_bytes=settings.trace_payload_max_bytes,
        settings=settings,
    )

    worker = getattr(request.app.state, "worker", None)
    has_worker = worker is not None and getattr(worker, "_running", False)

    run = svc.create_run(
        project_id=project_id,
        work_item_id=work_item_id,
        workflow_type=workflow_type,
        execution_mode=execution_mode,
        adapter_name=adapter_name,
        working_directory=working_directory,
        prompt_text=prompt_text,
        start_immediately=not has_worker,
    )

    if has_worker:
        worker.notify()
        executed = run
    else:
        adapter = build_adapter_for_run(adapter_name, settings, run.id)
        executed = svc.execute_with_adapter(run.id, adapter)

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/runs.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(executed), status_code=201)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{run_id}/answer")
async def answer_run_question(
    run_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)

    answer_text = str(data.get("answer", ""))
    svc = RunService(
        conn,
        trace_payload_max_bytes=settings.trace_payload_max_bytes,
        settings=settings,
    )
    worker = getattr(request.app.state, "worker", None)
    has_worker = worker is not None and getattr(worker, "_running", False)

    resumed_queued = svc.submit_answer_and_resume(run_id, answer_text, adapter=None)
    if has_worker:
        worker.notify()
        resumed = resumed_queued
    else:
        adapter = build_adapter_for_run(
            resumed_queued.adapter_name, settings, resumed_queued.id
        )
        resumed = svc.execute_with_adapter(resumed_queued.id, adapter)
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/runs.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(resumed), status_code=200)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{run_id}/cancel")
def cancel_run(
    run_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    svc = RunService(
        conn,
        trace_payload_max_bytes=settings.trace_payload_max_bytes,
        settings=settings,
    )
    cancelled = svc.cancel_run(run_id)
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/runs.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(cancelled))
    return RedirectResponse(url="/", status_code=303)


@router.get("/{run_id}/traces")
def list_run_traces(
    run_id: int,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    traces = RunService(
        conn, trace_payload_max_bytes=settings.trace_payload_max_bytes
    ).list_traces(run_id)
    return JSONResponse([asdict(t) for t in traces])


@router.get("/{run_id}/inspect")
def inspect_run(
    run_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    svc = RunService(conn, settings=settings)
    run = svc.get_run(run_id)
    traces = svc.list_traces(run_id)
    if wants_json(request):
        return JSONResponse({"run": asdict(run), "traces": [asdict(t) for t in traces]})
    return templates.TemplateResponse(
        request=request,
        name="partials/run_inspector.html",
        context={"run": run, "traces": traces, "focused_project": {"id": run.project_id}},
    )


def generate_run_events(
    run_id: int,
    conn: sqlite3.Connection,
    settings: Settings,
):
    """Generate Server-Sent Events lines for a run's live progress and trace events."""
    svc = RunService(conn, settings=settings)
    run = svc.get_run(run_id)

    # 1. Initial status event
    yield f"event: status\ndata: {json.dumps({'run_id': run.id, 'status': str(run.status)})}\n\n"

    # 2. Existing trace events
    traces = svc.list_traces(run.id)
    last_seq = 0
    for t in traces:
        last_seq = max(last_seq, t.seq)
        event_payload = {
            "id": t.id,
            "seq": t.seq,
            "event_type": str(t.event_type),
            "payload_json": t.payload_json,
            "redacted": t.redacted,
            "truncated": t.truncated,
            "created_at": t.created_at,
        }
        yield f"event: trace\ndata: {json.dumps({'run_id': run.id, 'event': event_payload})}\n\n"

    current_run = svc.get_run(run_id)
    if current_run.status in (
        RunStatus.COMPLETED,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
        RunStatus.PAUSED_ON_USER,
    ):
        yield f"event: done\ndata: {json.dumps({'run_id': run.id, 'status': str(current_run.status)})}\n\n"
        return

    # 3. Live stream subscription
    sub_queue = GLOBAL_RUN_BROADCASTER.subscribe(run_id)
    try:
        for _ in range(600):  # Maximum 60 seconds
            try:
                event = sub_queue.get(timeout=0.1)
            except queue.Empty:
                current_run = svc.get_run(run_id)
                if current_run.status in (
                    RunStatus.COMPLETED,
                    RunStatus.FAILED,
                    RunStatus.CANCELLED,
                    RunStatus.PAUSED_ON_USER,
                ):
                    yield f"event: done\ndata: {json.dumps({'run_id': run.id, 'status': str(current_run.status)})}\n\n"
                    break
                continue

            ev_type = event.get("type", "message")
            if ev_type == "trace":
                seq = event.get("event", {}).get("seq", 0)
                if seq == 0 or seq > last_seq:
                    if seq > 0:
                        last_seq = max(last_seq, seq)
                    else:
                        last_seq += 1
                        event.setdefault("event", {})["seq"] = last_seq
                    yield f"event: trace\ndata: {json.dumps(event)}\n\n"
            elif ev_type == "status":
                st = event.get("status")
                yield f"event: status\ndata: {json.dumps(event)}\n\n"
                if st in (
                    RunStatus.COMPLETED,
                    RunStatus.FAILED,
                    RunStatus.CANCELLED,
                    RunStatus.PAUSED_ON_USER,
                ):
                    yield f"event: done\ndata: {json.dumps({'run_id': run.id, 'status': st})}\n\n"
                    break
    finally:
        GLOBAL_RUN_BROADCASTER.unsubscribe(run_id, sub_queue)


@router.get("/{run_id}/stream")
def stream_run_events(
    run_id: int,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> StreamingResponse:
    gen = generate_run_events(run_id, conn, settings)
    return StreamingResponse(
        gen,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
