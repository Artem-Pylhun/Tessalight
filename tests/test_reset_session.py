"""Tests for work item session reset functionality (Part A, B, C)."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.main import create_app
from app.models import ActorType, ExecutionMode, SessionKind, SessionStatus, TaskStatus, WorkflowType, WorkItemStatus
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.sessions import SessionService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


def test_reset_work_item_session_service(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="ResetProj",
        repo_path="$CODE_ROOT/alpha-app",
    )
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(
        project_id=proj.id,
        title="Add Login Feature",
        kind="feature",
    )
    wi = wi_svc.transition_status_flexible(wi.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)
    wi = WorktreeService(db_conn, settings).ensure_worktree(wi.id)

    # 1. Create a coding session
    sess_svc = SessionService(db_conn, settings=settings)
    session = sess_svc.start_session(
        project_id=proj.id,
        work_item_id=wi.id,
        session_kind=SessionKind.CODING,
        adapter_name="hermes",
        native_session_id="hermes-native-old-123",
        working_directory=wi.worktree_path or "",
    )
    assert session.status == SessionStatus.ACTIVE
    assert session.native_session_id == "hermes-native-old-123"

    # 2. Create tasks with some DONE and some IN_PROGRESS
    task_svc = TaskService(db_conn)
    t1 = task_svc.create_task(project_id=proj.id, title="Step 1: Auth Schema", work_item_id=wi.id)
    t2 = task_svc.create_task(project_id=proj.id, title="Step 2: Password hashing", work_item_id=wi.id)
    task_svc.update_task_status(t1.id, TaskStatus.DONE)
    task_svc.update_task_status(t2.id, TaskStatus.IN_PROGRESS)

    # 3. Create a queued write run
    run_svc = RunService(db_conn, settings=settings)
    run = run_svc.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        task_id=t2.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        working_directory=wi.worktree_path or "",
        start_immediately=False,
    )
    assert run.status.value == "QUEUED"

    # 4. Perform session reset
    res = wi_svc.reset_work_item_session(wi.id, settings=settings, actor=ActorType.HUMAN)
    assert res["status"] == "reset"
    assert session.id in res["ended_sessions"]
    assert run.id in res["cancelled_runs"]
    assert set(res["reset_tasks"]) == {t1.id, t2.id}

    # Verify session is ENDED
    ended_sess = sess_svc.get_session(session.id)
    assert ended_sess.status == SessionStatus.ENDED
    assert sess_svc._repo.get_active_coding_for_work_item(wi.id) is None

    # Verify tasks are OPEN
    assert task_svc.get_task(t1.id).status == TaskStatus.OPEN
    assert task_svc.get_task(t2.id).status == TaskStatus.OPEN

    # Verify run is CANCELLED
    assert run_svc.get_run(run.id).status.value == "CANCELLED"


def test_reset_session_http_route(
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    app = create_app(settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")
    # Bootstrap session cookie
    home = client.get("/")
    assert home.status_code == 200

    headers = {
        "Origin": f"http://127.0.0.1:{settings.port}",
    }

    # Register project
    reg = client.post(
        "/projects",
        json={
            "name": "RouteProj",
            "repo_path": str(temp_git_repo),
            "default_branch": "main",
            "preferred_adapter": "noop",
            "focus": True,
        },
        headers={**headers, "Accept": "application/json"},
    )
    assert reg.status_code == 201
    proj_id = reg.json()["id"]

    # Create work item
    wi_resp = client.post(
        "/work-items",
        json={"project_id": proj_id, "title": "Route Feature", "kind": "feature"},
        headers={**headers, "Accept": "application/json"},
    )
    assert wi_resp.status_code == 201
    wi_id = wi_resp.json()["id"]

    # Post reset-session via JSON
    reset_resp = client.post(
        f"/work-items/{wi_id}/reset-session",
        headers={**headers, "Accept": "application/json"},
    )
    assert reset_resp.status_code == 200
    data = reset_resp.json()
    assert data["status"] == "reset"
    assert data["work_item_id"] == wi_id

    # Post reset-session via HTMX
    htmx_resp = client.post(
        f"/work-items/{wi_id}/reset-session",
        headers={**headers, "HX-Request": "true"},
    )
    assert htmx_resp.status_code == 200
    assert "text/html" in htmx_resp.headers["content-type"]
