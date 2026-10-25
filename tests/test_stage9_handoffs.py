"""Stage 9 tests: End-session handoffs, deterministic templates, and approved Obsidian persistence."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess

from fastapi.testclient import TestClient
import pytest

from app.cli import main as cli_main
from app.config import Settings
from app.main import create_app
from app.models import (
    ActorType,
    ApprovalStatus,
    ProposalType,
    SessionKind,
    SessionStatus,
    TaskStatus,
    WorkflowType,
    WorkItemKind,
    WorkItemStatus,
)
from app.services.approvals import ApprovalService
from app.services.briefing import BriefingService
from app.services.context_packer import ContextPacker
from app.services.handoffs import HandoffService
from app.services.projects import ProjectService
from app.services.sessions import SessionService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


def test_handoff_service_deterministic_template_generation(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Apollo",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Apollo",
        default_branch="main",
    )
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(
        project_id=proj.id,
        title="Add user authentication",
        kind=WorkItemKind.FEATURE,
    )
    wt_svc = WorktreeService(db_conn, settings)
    wi = wt_svc.ensure_worktree(wi.id)
    assert wi.worktree_path is not None
    wt_path = Path(wi.worktree_path)

    # Commit a new file inside the worktree
    (wt_path / "auth.py").write_text("def auth(): return True\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "auth.py"],
        cwd=str(wt_path),
        shell=False,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "Implement token auth helper"],
        cwd=str(wt_path),
        shell=False,
        check=True,
        capture_output=True,
    )

    # Create one open task and one completed task
    task_svc = TaskService(db_conn)
    t_open = task_svc.create_task(project_id=proj.id, work_item_id=wi.id, title="Configure JWT secret")
    t_done = task_svc.create_task(project_id=proj.id, work_item_id=wi.id, title="Write password hasher")
    task_svc.update_task_status(t_done.id, TaskStatus.DONE)

    # Start an active coding session
    sess_svc = SessionService(db_conn)
    sess = sess_svc.start_session(
        project_id=proj.id,
        work_item_id=wi.id,
        session_kind=SessionKind.CODING,
        working_directory=wi.worktree_path,
    )
    assert sess.status == SessionStatus.ACTIVE

    # Create handoff
    handoff_svc = HandoffService(db_conn, settings)
    result = handoff_svc.create_handoff(
        project_id=proj.id,
        work_item_id=wi.id,
        blockers=["Waiting on OAuth client ID"],
        next_steps=["Add refresh token endpoint", "Write unit tests"],
        custom_notes="Authentication helper completed; ready for refresh token work.",
    )

    assert result.project_id == proj.id
    assert result.work_item_id == wi.id
    assert result.session_id == sess.id
    assert result.handoff_approval is not None
    assert "Projects/Apollo/Handoffs/" in result.note_rel_path
    assert result.note_rel_path.endswith(".md")

    # Inspect note content
    content = result.note_content
    assert "# Handoff: #1 Add user authentication" in content
    assert "Implement token auth helper" in content
    assert "Configure JWT secret" in content
    assert "Write password hasher" in content
    assert "Waiting on OAuth client ID" in content
    assert "Add refresh token endpoint" in content
    assert "ahead of `main` by 1 commits" in content

    # Active session was cleanly ended
    sess_after = sess_svc.get_session(sess.id)
    assert sess_after.status == SessionStatus.ENDED


def test_handoff_creates_approval_proposal_without_writing_to_obsidian(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Beta",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Beta",
    )
    handoff_svc = HandoffService(db_conn, settings)
    result = handoff_svc.create_handoff(project_id=proj.id)

    # Approval proposal exists in PENDING state
    approval = ApprovalService(db_conn).get_approval(result.handoff_approval.id)
    assert approval.status == ApprovalStatus.PENDING
    assert approval.proposal_type == ProposalType.WRITE_OBSIDIAN_NOTE

    # Target file does NOT yet exist on disk in the vault!
    target_on_disk = temp_obsidian_vault / result.note_rel_path
    assert not target_on_disk.exists(), "Handoff note must NOT be written before human approval!"


def test_approving_handoff_writes_atomic_path_jailed_note_and_restores_context(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Gamma",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Gamma",
    )
    handoff_svc = HandoffService(db_conn, settings)
    result = handoff_svc.create_handoff(
        project_id=proj.id,
        custom_notes="Gamma session handoff for context restoration.",
        blockers=["None"],
        next_steps=["Deploy to staging"],
    )

    approval_svc = ApprovalService(
        db_conn,
        vault_root=settings.vault_root,
        max_payload_bytes=settings.trace_payload_max_bytes,
    )
    approved = approval_svc.approve(result.handoff_approval.id, reviewer_note="Looks great")
    assert approved.status == ApprovalStatus.APPROVED

    # Note now exists on disk in the vault!
    target_on_disk = temp_obsidian_vault / result.note_rel_path
    assert target_on_disk.exists()
    disk_content = target_on_disk.read_text(encoding="utf-8")
    assert "Gamma session handoff for context restoration" in disk_content
    assert "Deploy to staging" in disk_content

    # Simulate fresh cold restart of Tessella
    fresh_packer = ContextPacker(db_conn, settings)
    latest_handoff = fresh_packer.get_latest_handoff(proj.id)
    assert latest_handoff is not None
    assert latest_handoff.category == "handoff"
    assert latest_handoff.rel_path == result.note_rel_path

    # BriefingService also displays this handoff note
    briefing_svc = BriefingService(db_conn, settings)
    brief = briefing_svc.build_briefing(proj.id)
    categories = [n.category for n in brief.obsidian.notes]
    assert "handoff" in categories
    paths = [n.rel_path for n in brief.obsidian.notes]
    assert result.note_rel_path in paths


def test_handoff_optional_findings_and_decisions_proposals(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Delta",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Delta",
    )
    handoff_svc = HandoffService(db_conn, settings)
    result = handoff_svc.create_handoff(
        project_id=proj.id,
        findings=["SQLite WAL mode yields 10x write throughput", "Memory footprint remains < 30MB"],
        decisions=["Use plain sqlite3 rather than ORM", "Defer Langfuse until cloud tier"],
    )

    assert result.findings_approval is not None
    assert result.decisions_approval is not None

    approval_svc = ApprovalService(db_conn, vault_root=settings.vault_root)
    # Approve findings
    app_f = approval_svc.approve(result.findings_approval.id)
    assert app_f.status == ApprovalStatus.APPROVED
    findings_file = temp_obsidian_vault / "Projects" / "Delta" / "Findings.md"
    assert findings_file.exists()
    assert "10x write throughput" in findings_file.read_text(encoding="utf-8")

    # Approve decisions
    app_d = approval_svc.approve(result.decisions_approval.id)
    assert app_d.status == ApprovalStatus.APPROVED
    decisions_file = temp_obsidian_vault / "Projects" / "Delta" / "Decisions.md"
    assert decisions_file.exists()
    assert "Defer Langfuse" in decisions_file.read_text(encoding="utf-8")


def test_handoff_http_routes_htmx_and_json(
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    app = create_app(settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")
    client.get("/")
    headers = {"Origin": f"http://127.0.0.1:{settings.port}"}

    # Register project
    p_resp = client.post(
        "/projects",
        json={"name": "Epsilon", "repo_path": "$CODE_ROOT/alpha-app", "obsidian_path": "Projects/Epsilon", "focus": True},
        headers=headers,
    )
    assert p_resp.status_code == 201
    proj_id = p_resp.json()["id"]

    # Trigger handoff via JSON API
    h_resp = client.post(
        "/handoff",
        json={
            "project_id": proj_id,
            "blockers": "Need server credentials",
            "next_steps": "Setup CI/CD pipeline",
            "notes": "Epsilon handoff via API",
        },
        headers=headers,
    )
    assert h_resp.status_code == 201
    data = h_resp.json()
    assert data["project_id"] == proj_id
    assert "approval_id" in data
    assert "Projects/Epsilon/Handoffs/" in data["note_rel_path"]

    # Trigger handoff via HTMX form
    htmx_headers = {**headers, "HX-Request": "true"}
    htmx_resp = client.post(
        "/handoff",
        data={"project_id": str(proj_id), "notes": "HTMX handoff"},
        headers=htmx_headers,
    )
    assert htmx_resp.status_code == 200
    assert "Approval Queue" in htmx_resp.text
    assert "write_obsidian_note" in htmx_resp.text


def test_handoff_cli_command(
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from app.db import connect_db, init_db

    init_db(settings.db_path)
    conn = connect_db(settings.db_path)
    proj = ProjectService(conn, settings).register_project(
        name="Zeta",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Zeta",
        focus=True,
    )
    conn.close()

    exit_code = cli_main(["handoff", "--blockers", "None", "--next-steps", "Ship it"], settings=settings)
    assert exit_code == 0
    captured = capsys.readouterr().out
    assert "Created handoff proposal #" in captured
    assert "Projects/Zeta/Handoffs/" in captured
