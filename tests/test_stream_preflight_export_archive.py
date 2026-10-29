"""Tests for SSE test streaming, merge pre-flight conflict assistant, HTML export, and worktree archiving."""

from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest

from app.config import Settings
from app.db import connect_db, init_db
from app.models import ActorType, WorkItemKind, WorkItemStatus
from app.services.client_reports import ClientReportService
from app.services.git_info import run_git
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService
from app.services.worktrees import _WORKTREE_TEST_CACHE, WorktreeService


def test_client_html_report_export(tmp_path: Path) -> None:
    """Test standalone HTML client progress report generation."""
    db_file = tmp_path / "test.db"
    conn = connect_db(db_file)
    init_db(conn)

    now = "2026-10-29T00:00:00"
    conn.execute(
        "INSERT INTO projects (id, name, slug, repo_path, obsidian_path, created_at, updated_at) "
        "VALUES (1, 'Analytics Platform', 'analytics', '$CODE_ROOT', 'Projects/Analytics', ?, ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO work_items (id, project_id, title, slug, kind, status, description, created_at, updated_at) "
        "VALUES (1, 1, 'Realtime Dashboard', 'dash', 'feature', 'DONE', 'Client spec: Must render SVG graphs.', ?, ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO tasks (id, project_id, work_item_id, title, status, created_at, updated_at) "
        "VALUES (1, 1, 1, 'Setup Chart.js renderer', 'DONE', ?, ?)",
        (now, now),
    )
    conn.commit()

    svc = ClientReportService(conn)
    html_doc = svc.generate_html_report(1)

    assert "<!DOCTYPE html>" in html_doc
    assert "Analytics Platform" in html_doc
    assert "Realtime Dashboard" in html_doc
    assert "Must render SVG graphs" in html_doc
    assert "Setup Chart.js renderer" in html_doc
    assert "@media print" in html_doc
    assert "window.print()" in html_doc
    conn.close()


def test_worktree_test_streaming_and_caching(
    db_conn: sqlite3.Connection, settings: Settings, temp_git_repo: Path
) -> None:
    """Test SSE streaming of worktree tests and cache recording."""
    proj = ProjectService(db_conn, settings).register_project(
        name="Stream Proj",
        repo_path="$CODE_ROOT/alpha-app",
        preferred_adapter="noop",
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id,
        title="Streaming Tests Feature",
        kind=WorkItemKind.FEATURE,
    )
    wt_svc = WorktreeService(db_conn, settings)
    assigned = wt_svc.ensure_worktree(wi.id)
    assert assigned.worktree_path is not None

    events = list(wt_svc.stream_worktree_tests(wi.id, custom_command="python --version"))
    assert len(events) >= 2
    assert any("event: start" in ev for ev in events)
    assert any("event: done" in ev for ev in events)
    assert wi.id in _WORKTREE_TEST_CACHE
    assert _WORKTREE_TEST_CACHE[wi.id]["passed"] is True
    assert "python" in _WORKTREE_TEST_CACHE[wi.id]["command"]


def test_preflight_conflict_detection_and_resolution_prompt(
    db_conn: sqlite3.Connection, settings: Settings, temp_git_repo: Path
) -> None:
    """Test merge preflight diff inspection and potential conflict extraction."""
    proj = ProjectService(db_conn, settings).register_project(
        name="Preflight Conflict Proj",
        repo_path="$CODE_ROOT/alpha-app",
        preferred_adapter="noop",
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id,
        title="Conflict Check Feature",
        kind=WorkItemKind.FEATURE,
    )
    wt_svc = WorktreeService(db_conn, settings)
    wt_svc.ensure_worktree(wi.id)

    diff_data = wt_svc.get_worktree_diff(wi.id)
    assert "potential_conflicted_files" in diff_data
    assert isinstance(diff_data["potential_conflicted_files"], list)


def test_archive_worktree_safe_cleanup(
    db_conn: sqlite3.Connection, settings: Settings, temp_git_repo: Path
) -> None:
    """Test safe worktree archiving, tag creation, and removal from disk."""
    proj = ProjectService(db_conn, settings).register_project(
        name="Archive Proj",
        repo_path="$CODE_ROOT/alpha-app",
        preferred_adapter="noop",
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id,
        title="Archive Feature",
        kind=WorkItemKind.FEATURE,
    )
    wt_svc = WorktreeService(db_conn, settings)
    assigned = wt_svc.ensure_worktree(wi.id)
    wt_path = Path(assigned.worktree_path)
    assert wt_path.exists()

    result = wt_svc.archive_worktree(wi.id, actor=ActorType.HUMAN)
    assert result["archived"] is True
    assert "archive/wi-" in result["tag"]

    # Verify worktree directory is removed
    assert not wt_path.exists()

    # Verify assignment cleared in DB
    refreshed_wi = WorkItemService(db_conn).get_work_item(wi.id)
    assert refreshed_wi.worktree_path is None
