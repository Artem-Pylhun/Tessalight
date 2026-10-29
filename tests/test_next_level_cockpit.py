"""Tests for granular step execution, worktree undo time machine, and client release report."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.db import connect_db, init_db
from app.main import create_app
from app.models import ActorType, TaskStatus, WorkItemKind, WorkItemStatus
from app.services.client_reports import ClientReportService
from app.services.projects import ProjectService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService
from app.services.worktrees import _WORKTREE_TEST_CACHE, WorktreeService


def test_client_report_service(tmp_path: Path) -> None:
    """Test client progress report generation."""
    db_file = tmp_path / "test.db"
    conn = connect_db(db_file)
    init_db(conn)

    # Insert test project
    now = "2026-10-27T00:00:00"
    conn.execute(
        "INSERT INTO projects (id, name, slug, repo_path, obsidian_path, created_at, updated_at) "
        "VALUES (1, 'Billing System', 'billing', '$CODE_ROOT', 'Projects/Billing', ?, ?)",
        (now, now),
    )
    # Insert completed work item with client spec
    conn.execute(
        "INSERT INTO work_items (id, project_id, title, slug, kind, status, description, created_at, updated_at) "
        "VALUES (1, 1, 'Invoice PDF Export', 'inv', 'feature', 'DONE', 'Client spec: Must generate monthly invoices with VAT.', ?, ?)",
        (now, now),
    )
    # Insert task
    conn.execute(
        "INSERT INTO tasks (id, project_id, work_item_id, title, status, created_at, updated_at) "
        "VALUES (1, 1, 1, 'Generate PDF template', 'DONE', ?, ?)",
        (now, now),
    )
    conn.commit()

    svc = ClientReportService(conn)
    report = svc.generate_report(1)

    assert report["project_name"] == "Billing System"
    assert report["done_count"] == 1
    assert "Invoice PDF Export" in report["markdown"]
    assert "Must generate monthly invoices with VAT" in report["markdown"]
    assert "[x] Generate PDF template" in report["markdown"]
    assert "Projects/Billing/Client Updates" in report["suggested_rel_path"]
    conn.close()


def test_worktree_safety_net_and_tasks_workflow(
    settings: Settings, temp_git_repo: Path
) -> None:
    """Integration test for task step run, worktree discard, undo commit, and fix tests endpoints."""
    app = create_app(settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")
    client.get("/")
    headers = {
        "Origin": f"http://127.0.0.1:{settings.port}",
        "Accept": "application/json",
    }

    # 1. Register project
    p_resp = client.post(
        "/projects",
        json={"name": "Safety Proj", "repo_path": "$CODE_ROOT/alpha-app", "preferred_adapter": "noop", "focus": True},
        headers=headers,
    )
    proj_id = p_resp.json()["id"]

    # 2. Create work item & worktree
    wi_resp = client.post(
        "/work-items",
        json={"project_id": proj_id, "title": "Safety Work Item", "kind": "feature"},
        headers=headers,
    )
    wi_id = wi_resp.json()["id"]

    wt_resp = client.post(f"/work-items/{wi_id}/worktree", headers=headers)
    assert wt_resp.status_code in (200, 201)
    wt_dir = Path(wt_resp.json()["worktree_path"])

    # 3. Create task linked to work item
    t_resp = client.post(
        "/tasks",
        json={"project_id": proj_id, "work_item_id": wi_id, "title": "Step 1: Write auth service"},
        headers=headers,
    )
    assert t_resp.status_code == 201
    task_id = t_resp.json()["id"]

    # 4. Toggle task status
    tog_resp = client.post(f"/tasks/{task_id}/toggle", headers=headers)
    assert tog_resp.status_code == 200
    assert tog_resp.json()["status"] == "DONE"

    tog_resp2 = client.post(f"/tasks/{task_id}/toggle", headers=headers)
    assert tog_resp2.status_code == 200
    assert tog_resp2.json()["status"] == "OPEN"

    # 5. Dispatch single task step to agent
    step_resp = client.post(f"/work-items/{wi_id}/tasks/{task_id}/run", headers=headers)
    assert step_resp.status_code == 201
    assert "Step 1: Write auth service" in step_resp.json()["prompt_text"]

    # 6. Discard dirty changes in worktree
    (wt_dir / "src.py").write_text("def dirty(): pass", encoding="utf-8")
    discard_resp = client.post(f"/work-items/{wi_id}/discard-changes", headers=headers)
    assert discard_resp.status_code == 200
    assert "dirty" not in (wt_dir / "src.py").read_text(encoding="utf-8")

    # 7. Test failure fix dispatch
    _WORKTREE_TEST_CACHE[wi_id] = {
        "command": "pytest",
        "exit_code": 1,
        "output": "AssertionError: expected True but got False",
        "passed": False,
    }
    fix_resp = client.post(f"/work-items/{wi_id}/fix-tests", headers=headers)
    assert fix_resp.status_code == 201
    assert "AssertionError: expected True" in fix_resp.json()["prompt_text"]

    # 8. Client Report generation and Obsidian note proposal
    rep_resp = client.get(f"/projects/{proj_id}/client-report", headers=headers)
    assert rep_resp.status_code == 200
    rep_data = rep_resp.json()
    assert rep_data["project_name"] == "Safety Proj"

    prop_resp = client.post(f"/projects/{proj_id}/client-report/propose-note", headers=headers)
    assert prop_resp.status_code == 201
    assert prop_resp.json()["status"] == "PENDING"
