"""Stage 12 tests: SSE streaming, trace inspector partial, and zero-CDN UI validation."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

import pytest
from starlette.requests import Request

from app.api.routes_runs import generate_run_events, inspect_run, stream_run_events
from app.config import Settings
from app.models import (
    ExecutionMode,
    RunStatus,
    TraceEventType,
    WorkflowType,
)
from app.services.projects import ProjectService
from app.services.runs import RunService
from scripts.check_quality import check_templates_no_external_cdns


def test_templates_remain_strictly_zero_cdn() -> None:
    errors = check_templates_no_external_cdns()
    assert errors == []


def test_sse_stream_yields_status_and_traces(
    db_conn: sqlite3.Connection,
    settings: Settings,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="SSE Stream Project", repo_path="$CODE_ROOT/p_sse"
    )
    runs = RunService(db_conn, settings=settings)

    run = runs.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.ASK,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Streaming test question",
        start_immediately=False,
    )

    # Record some initial trace events
    runs.record_trace(run.id, TraceEventType.CONTEXT_PACK, {"ctx": "test context"})
    runs.record_trace(run.id, TraceEventType.ASSISTANT_TEXT, {"text": "Processing question..."})

    # Mark completed
    runs.start_run(run.id)
    runs.record_trace(run.id, TraceEventType.ASSISTANT_TEXT, {"text": "Final answer."})
    runs._repo.finalize(
        run.id,
        status=RunStatus.COMPLETED,
        summary_text="Answered question",
        prompt_tokens=120,
        completion_tokens=40,
        duration_ms=250,
    )

    # Verify HTTP endpoint returns proper headers
    response = stream_run_events(run.id, conn=db_conn, settings=settings)
    assert response.status_code == 200
    assert response.media_type == "text/event-stream"
    assert response.headers["Cache-Control"] == "no-cache"

    # Execute stream generator directly and verify SSE output
    chunks = list(generate_run_events(run.id, conn=db_conn, settings=settings))
    all_output = "".join(chunks)
    assert "event: status" in all_output
    assert "event: trace" in all_output
    assert "event: done" in all_output
    assert "Final answer." in all_output
    assert '"status": "COMPLETED"' in all_output


def test_trace_inspector_renders_metadata_and_payloads(
    db_conn: sqlite3.Connection,
    settings: Settings,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Inspector Project", repo_path="$CODE_ROOT/p_inspect"
    )
    runs = RunService(db_conn, settings=settings)

    run = runs.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Inspect this run",
        start_immediately=True,
    )
    runs.record_trace(run.id, TraceEventType.ASSISTANT_TEXT, {"text": "Inspector assistant note."})
    runs.record_trace(run.id, TraceEventType.GUARDRAIL, {"note": "Security check ok."})
    runs._repo.finalize(
        run.id,
        status=RunStatus.COMPLETED,
        summary_text="Research inspection completed",
        prompt_tokens=555,
        completion_tokens=77,
        duration_ms=432,
    )

    scope = {
        "type": "http",
        "method": "GET",
        "path": f"/runs/{run.id}/inspect",
        "headers": [(b"accept", b"text/html")],
    }
    req = Request(scope)

    resp = inspect_run(run.id, request=req, conn=db_conn, settings=settings)
    assert resp.status_code == 200
    html_body = resp.body.decode("utf-8")

    assert f"Run #{run.id} Details" in html_body
    assert "555" in html_body  # prompt tokens
    assert "77" in html_body   # completion tokens
    assert "432 ms" in html_body
    assert "Research inspection completed" in html_body
    assert "Inspector assistant note." in html_body
    assert "tag-guardrail" in html_body


def test_trace_inspector_json_mode(
    db_conn: sqlite3.Connection,
    settings: Settings,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="JSON Inspect", repo_path="$CODE_ROOT/p_json"
    )
    runs = RunService(db_conn, settings=settings)

    run = runs.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.ASK,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="JSON test",
        start_immediately=True,
    )
    runs.record_trace(run.id, TraceEventType.ASSISTANT_TEXT, {"text": "JSON text"})

    scope = {
        "type": "http",
        "method": "GET",
        "path": f"/runs/{run.id}/inspect",
        "headers": [(b"accept", b"application/json")],
    }
    req = Request(scope)

    resp = inspect_run(run.id, request=req, conn=db_conn, settings=settings)
    assert resp.status_code == 200
    data = json.loads(resp.body.decode("utf-8"))

    assert "run" in data
    assert "traces" in data
    assert data["run"]["id"] == run.id
    assert len(data["traces"]) == 1
    assert "JSON text" in data["traces"][0]["payload_json"]


def test_dashboard_context_latest_run_traces_and_inspector_modal(
    db_conn: sqlite3.Connection,
    settings: Settings,
) -> None:
    from app.api.deps import build_dashboard_context, templates

    proj = ProjectService(db_conn, settings).register_project(
        name="Dashboard Trace Test", repo_path="$CODE_ROOT/p_dash_trace", focus=True
    )
    runs = RunService(db_conn, settings=settings)
    run = runs.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.ASK,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Dashboard trace question",
        start_immediately=True,
    )
    runs.record_trace(run.id, TraceEventType.CONTEXT_PACK, {"files": ["main.py"]})
    runs.record_trace(run.id, TraceEventType.ASSISTANT_TEXT, {"text": "Dashboard trace answer."})
    runs._repo.finalize(
        run.id,
        status=RunStatus.COMPLETED,
        summary_text="Finished dashboard run",
    )

    ctx = build_dashboard_context(db_conn, settings)
    assert "latest_run_traces" in ctx
    assert len(ctx["latest_run_traces"]) == 2
    assert str(ctx["latest_run_traces"][0].event_type) in ("CONTEXT_PACK", "context_pack")
    assert str(ctx["latest_run_traces"][1].event_type) in ("ASSISTANT_TEXT", "assistant_text")

    # Render dashboard template and verify inspector modal and inspect elements
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(b"accept", b"text/html")],
    }
    req = Request(scope)
    html = templates.get_template("dashboard.html").render({**ctx, "request": req})
    assert 'id="run-inspector-modal"' in html
    assert 'id="runs-panel"' in html
    assert 'openRunInspectorModal' in html
    assert f'hx-get="/runs/{run.id}/inspect"' in html
    assert 'Inspect Full Trace' in html
