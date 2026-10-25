"""Stage 1 tests: config, SQLite WAL/FK, idempotent schema.sql, and repository layer."""

from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest

from app.config import ConfigError, Settings, expand_configured_path, validate_loopback_host
from app.db import immediate_transaction, init_db
from app.models import (
    ActorType,
    ApprovalStatus,
    ExecutionMode,
    NoteType,
    ProposalType,
    RunStatus,
    SessionKind,
    SessionStatus,
    TaskStatus,
    TraceEventType,
    WorkflowType,
    WorkItemEventType,
    WorkItemKind,
    WorkItemStatus,
    slugify,
)
from app.repositories import (
    ApprovalRepository,
    NoteRepository,
    ProjectRepository,
    RunRepository,
    SessionRepository,
    TaskRepository,
    WorkItemRepository,
)


def test_config_loopback_validation_and_root_expansion(temp_roots: dict[str, Path]) -> None:
    assert validate_loopback_host("127.0.0.1") == "127.0.0.1"
    assert validate_loopback_host("localhost") == "localhost"
    with pytest.raises(ConfigError):
        validate_loopback_host("0.0.0.0")
    with pytest.raises(ConfigError):
        Settings(
            data_dir=temp_roots["data_dir"],
            db_path=temp_roots["db_path"],
            worktrees_dir=temp_roots["worktrees_dir"],
            host="192.168.1.5",
        )

    code_path = expand_configured_path(
        "$CODE_ROOT/my-proj",
        code_root=temp_roots["code_root"],
        vault_root=temp_roots["vault_root"],
    )
    assert code_path == (temp_roots["code_root"] / "my-proj").resolve()

    vault_path = expand_configured_path(
        "${VAULT_ROOT}/Projects/Alpha",
        code_root=temp_roots["code_root"],
        vault_root=temp_roots["vault_root"],
    )
    assert vault_path == (temp_roots["vault_root"] / "Projects" / "Alpha").resolve()

    with pytest.raises(ConfigError):
        expand_configured_path("$CODE_ROOT/my-proj", code_root=None)
    with pytest.raises(ConfigError):
        expand_configured_path("$VAULT_ROOT/Notes", vault_root=None)


def test_sqlite_wal_foreign_keys_and_idempotent_schema(
    settings: Settings, db_conn: sqlite3.Connection
) -> None:
    # Re-applying schema.sql must be idempotent
    init_db(db_conn)
    init_db(settings.db_path)

    journal_mode = db_conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert str(journal_mode).lower() == "wal"

    fk_enabled = db_conn.execute("PRAGMA foreign_keys;").fetchone()[0]
    assert int(fk_enabled) == 1

    tables = {
        row[0]
        for row in db_conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    expected_tables = {
        "projects",
        "work_items",
        "work_item_events",
        "agent_sessions",
        "runs",
        "trace_events",
        "tasks",
        "notes",
        "approvals",
    }
    assert expected_tables.issubset(tables)


def test_project_repository_and_single_focus(db_conn: sqlite3.Connection) -> None:
    repo = ProjectRepository(db_conn)
    p1 = repo.create(
        name="Alpha",
        slug=slugify("Alpha"),
        alias="a",
        repo_path="$CODE_ROOT/alpha",
        obsidian_path="Projects/Alpha",
        is_focused=True,
    )
    p2 = repo.create(
        name="Beta",
        slug=slugify("Beta"),
        alias="b",
        repo_path="$CODE_ROOT/beta",
        is_focused=True,
    )

    focused = repo.get_focused()
    assert focused is not None
    assert focused.id == p2.id
    assert repo.get_by_id(p1.id).is_focused is False  # type: ignore[union-attr]

    refocused = repo.set_focus(p1.id)
    assert refocused is not None and refocused.is_focused is True
    assert repo.get_by_identifier("b").is_focused is False  # type: ignore[union-attr]

    # Partial unique index prevents two focused rows even on raw SQL
    with pytest.raises(sqlite3.IntegrityError):
        db_conn.execute("UPDATE projects SET is_focused = 1 WHERE id = ?", (p2.id,))


def test_work_items_and_append_only_events_triggers(db_conn: sqlite3.Connection) -> None:
    proj = ProjectRepository(db_conn).create(
        name="Alpha", slug="alpha", repo_path="$CODE_ROOT/alpha"
    )
    wi_repo = WorkItemRepository(db_conn)
    item = wi_repo.create(
        project_id=proj.id,
        title="Add SQLite schema",
        slug=slugify("Add SQLite schema"),
        kind=WorkItemKind.FEATURE,
    )
    ev = wi_repo.append_event(
        work_item_id=item.id,
        event_type=WorkItemEventType.CREATED,
        actor=ActorType.HUMAN,
        to_status=WorkItemStatus.BACKLOG,
        detail={"title": item.title},
    )
    assert ev.to_status == WorkItemStatus.BACKLOG

    # Triggers reject UPDATE and DELETE on work_item_events
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db_conn.execute("UPDATE work_item_events SET actor = 'agent' WHERE id = ?", (ev.id,))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db_conn.execute("DELETE FROM work_item_events WHERE id = ?", (ev.id,))


def test_sessions_runs_traces_tasks_notes_and_approvals_repos(
    db_conn: sqlite3.Connection,
) -> None:
    proj = ProjectRepository(db_conn).create(
        name="Alpha", slug="alpha", repo_path="$CODE_ROOT/alpha"
    )
    wi = WorkItemRepository(db_conn).create(
        project_id=proj.id, title="Feature X", slug="feature-x"
    )

    sess_repo = SessionRepository(db_conn)
    s1 = sess_repo.create(
        project_id=proj.id,
        work_item_id=wi.id,
        session_kind=SessionKind.CODING,
        adapter_name="noop",
        working_directory="/tmp/wt1",
    )
    # Schema blocks a second active CODING session for same work item
    with pytest.raises(sqlite3.IntegrityError):
        sess_repo.create(
            project_id=proj.id,
            work_item_id=wi.id,
            session_kind=SessionKind.CODING,
            adapter_name="noop",
            working_directory="/tmp/wt1",
        )
    # Research sessions may run in parallel
    s_research = sess_repo.create(
        project_id=proj.id,
        work_item_id=wi.id,
        session_kind=SessionKind.RESEARCH,
        adapter_name="noop",
    )
    assert s_research.status == SessionStatus.ACTIVE

    run_repo = RunRepository(db_conn)
    r1 = run_repo.create(
        project_id=proj.id,
        work_item_id=wi.id,
        session_id=s1.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        working_directory="/tmp/wt1",
        status=RunStatus.RUNNING,
    )
    # Schema blocks second active WORKSPACE_WRITE run on same work item or directory
    with pytest.raises(sqlite3.IntegrityError):
        run_repo.create(
            project_id=proj.id,
            work_item_id=wi.id,
            workflow_type=WorkflowType.CONTINUE,
            execution_mode=ExecutionMode.WORKSPACE_WRITE,
            working_directory="/tmp/wt2",
            status=RunStatus.RUNNING,
        )

    t1 = run_repo.append_trace_event(
        run_id=r1.id,
        event_type=TraceEventType.CONTEXT_PACK,
        payload_json='{"ok": true}',
    )
    t2 = run_repo.append_trace_event(
        run_id=r1.id,
        event_type=TraceEventType.ASSISTANT_TEXT,
        payload_json='{"text": "done"}',
    )
    assert [t1.seq, t2.seq] == [1, 2]

    app_repo = ApprovalRepository(db_conn)
    ap = app_repo.create(
        project_id=proj.id,
        work_item_id=wi.id,
        run_id=r1.id,
        proposal_type=ProposalType.CREATE_TASK,
        payload_json='{"title": "Write tests"}',
    )
    assert app_repo.transition_from_pending(
        ap.id, new_status=ApprovalStatus.APPROVED, mark_executed=True
    )
    # Second transition attempt returns False (idempotent guard)
    assert not app_repo.transition_from_pending(
        ap.id, new_status=ApprovalStatus.APPROVED, mark_executed=True
    )

    task = TaskRepository(db_conn).create(
        project_id=proj.id,
        work_item_id=wi.id,
        title="Write tests",
        source_approval_id=ap.id,
    )
    assert task.status == TaskStatus.OPEN

    note = NoteRepository(db_conn).create(
        project_id=proj.id,
        work_item_id=wi.id,
        note_type=NoteType.DECISION,
        title="Use WAL",
        content="SQLite WAL mode enabled.",
    )
    assert len(note.sha256) == 64

    # Nested immediate_transaction savepoint rollback test
    with immediate_transaction(db_conn):
        TaskRepository(db_conn).create(project_id=proj.id, title="Kept task")
        with pytest.raises(RuntimeError):
            with immediate_transaction(db_conn):
                TaskRepository(db_conn).create(project_id=proj.id, title="Rolled back task")
                raise RuntimeError("boom")

    titles = [t.title for t in TaskRepository(db_conn).list_by_project(proj.id)]
    assert "Kept task" in titles
    assert "Rolled back task" not in titles
