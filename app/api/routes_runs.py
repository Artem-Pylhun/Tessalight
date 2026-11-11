"""Run creation, adapter execution, cancellation, and trace inspection routes."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
import json
from pathlib import Path
import queue
import sqlite3
import time

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse

from app.agents.antigravity import AntigravityAgentAdapter
from app.agents.base import CodingAgentAdapter
from app.agents.factory import build_adapter
from app.agents.hermes import HermesAgentAdapter
from app.agents.noop import NoopAgentAdapter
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
from app.models import ExecutionMode, RunStatus, WorkflowType
from app.services import ValidationError
from app.services.projects import ProjectService
from app.services.live_output import GLOBAL_LIVE_OUTPUT
from app.services.runs import GLOBAL_RUN_BROADCASTER, RunService

router = APIRouter(prefix="/runs", tags=["runs"])


def build_adapter_for_run(
    adapter_name: str,
    settings: Settings,
    run_id: int,
) -> CodingAgentAdapter:
    return build_adapter(adapter_name, settings, run_id)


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
        resumed = svc.execute_with_adapter(
            resumed_queued.id,
            adapter,
            chain_adapter_factory=lambda r: build_adapter_for_run(r.adapter_name, settings, r.id),
        )
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/runs.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(resumed), status_code=200)
    return RedirectResponse(url=await return_url(request), status_code=303)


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


@router.get("/metrics")
def get_project_run_metrics(
    project_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    from app.services.telemetry import TelemetryService

    resolved_project_id = project_id
    if resolved_project_id is None:
        focused = ProjectService(conn, settings).get_focused_project()
        if focused is None:
            return JSONResponse({"total_runs": 0})
        resolved_project_id = focused.id
    return JSONResponse(TelemetryService(conn).get_project_metrics(resolved_project_id))


@router.get("/{run_id}/spans.json")
def get_run_spans_json(
    run_id: int,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    from app.services.telemetry import TelemetryService

    RunService(conn, settings=settings).get_run(run_id)
    tel = TelemetryService(conn)
    spans = tel.list_spans_for_run(run_id)
    return JSONResponse(
        {
            "run_id": run_id,
            "spans": [asdict(s) for s in spans],
            "otlp": tel.export_otlp_json(run_id),
        }
    )


@router.get("/{run_id}/inspect")
def inspect_run(
    run_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.telemetry import TelemetryService

    svc = RunService(conn, settings=settings)
    run = svc.get_run(run_id)
    traces = svc.list_traces(run_id)
    spans = TelemetryService(conn).list_spans_for_run(run_id)
    if wants_json(request):
        return JSONResponse(
            {
                "run": asdict(run),
                "traces": [asdict(t) for t in traces],
                "spans": [asdict(s) for s in spans],
            }
        )
    return templates.TemplateResponse(
        request=request,
        name="partials/run_inspector.html",
        context={
            "run": run,
            "traces": traces,
            "spans": spans,
            "focused_project": {"id": run.project_id},
        },
    )


_TERMINAL_RUN_STATUSES = (
    RunStatus.COMPLETED,
    RunStatus.FAILED,
    RunStatus.CANCELLED,
    RunStatus.PAUSED_ON_USER,
)


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _live_as_trace(run_id: int, text: str) -> str:
    """Render a live chunk as a seq-less stream-delta trace event (understood by sse-stream.js)."""
    return _sse(
        "trace",
        {
            "run_id": run_id,
            "event": {
                "id": 0,
                "seq": 0,
                "event_type": "ASSISTANT_TEXT",
                "payload_json": json.dumps({"text": text, "stream_delta": True}),
                "redacted": 0,
                "truncated": 0,
                "created_at": "",
            },
        },
    )


def generate_run_events(
    run_id: int,
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    include_traces: bool = True,
    max_seconds: float | None = None,
    poll_interval: float = 0.25,
    keepalive_seconds: float = 15.0,
):
    """Generate Server-Sent Events for a run: persisted traces, buffered live output, then live follow.

    Live output chunks are replayed from the in-memory hub so viewers that connect mid-run see
    everything emitted so far. Live deltas never advance the persisted-trace sequence cursor.
    """
    svc = RunService(conn, settings=settings)
    run = svc.get_run(run_id)
    if max_seconds is None:
        max_seconds = float(getattr(settings, "run_timeout_seconds", 600) or 600) + 120.0

    # Subscribe before snapshotting so no chunk falls between replay and follow.
    sub_queue = GLOBAL_RUN_BROADCASTER.subscribe(run_id)
    try:
        yield _sse("status", {"run_id": run.id, "status": str(run.status), "work_item_id": run.work_item_id})

        last_seq = 0
        if include_traces:
            for t in svc.list_traces(run.id):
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
                yield _sse("trace", {"run_id": run.id, "event": event_payload})

        live_text, live_offset = GLOBAL_LIVE_OUTPUT.snapshot(run_id)
        if live_text:
            yield _sse("live", {"run_id": run.id, "offset": live_offset - len(live_text), "text": live_text, "replay": True})
            if include_traces:
                yield _live_as_trace(run.id, live_text)

        current_run = svc.get_run(run_id)
        if current_run.status in _TERMINAL_RUN_STATUSES:
            yield _sse("done", {"run_id": run.id, "status": str(current_run.status), "work_item_id": run.work_item_id})
            return

        deadline = time.monotonic() + max_seconds
        last_activity = time.monotonic()
        while time.monotonic() < deadline:
            try:
                event = sub_queue.get(timeout=poll_interval)
            except queue.Empty:
                if time.monotonic() - last_activity >= keepalive_seconds:
                    last_activity = time.monotonic()
                    yield ": keepalive\n\n"
                current_run = svc.get_run(run_id)
                if current_run.status in _TERMINAL_RUN_STATUSES:
                    yield _sse("done", {"run_id": run.id, "status": str(current_run.status), "work_item_id": run.work_item_id})
                    break
                continue

            last_activity = time.monotonic()
            ev_type = event.get("type", "message")
            if ev_type == "live":
                if int(event.get("offset", 0)) < live_offset:
                    continue  # already included in the replay snapshot
                live_offset = int(event.get("offset", 0)) + len(event.get("text", ""))
                yield _sse("live", event)
                if include_traces:
                    yield _live_as_trace(run.id, str(event.get("text", "")))
            elif ev_type == "trace":
                if not include_traces:
                    continue
                ev = event.get("event", {})
                seq = int(ev.get("seq", 0) or 0)
                payload_raw = ev.get("payload_json") or ""
                is_delta = '"stream_delta": true' in payload_raw
                if is_delta:
                    yield _sse("trace", event)  # transient chunk: never moves the cursor
                elif seq == 0 or seq > last_seq:
                    if seq > 0:
                        last_seq = seq
                    yield _sse("trace", event)
            elif ev_type == "status":
                st = event.get("status")
                yield _sse("status", {**event, "work_item_id": run.work_item_id})
                if st in _TERMINAL_RUN_STATUSES:
                    yield _sse("done", {"run_id": run.id, "status": st, "work_item_id": run.work_item_id})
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


@router.get("/{run_id}/live-tokens")
def stream_live_tokens(
    run_id: int,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> StreamingResponse:
    """SSE of raw live adapter output only (token deltas / stdout), replayed from the start."""
    gen = generate_run_events(run_id, conn, settings, include_traces=False)
    return StreamingResponse(
        gen,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )

