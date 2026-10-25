"""Stage 10 tests: Atomic Obsidian writes, SHA-256 optimistic concurrency, diffs, and plan approval."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.api.deps import build_approval_views, build_dashboard_context
from app.config import Settings
from app.main import create_app
from app.models import ApprovalStatus, NoteType, ProposalType
from app.services import ConflictError, SecurityViolationError
from app.services.approvals import ApprovalService
from app.services.obsidian_writer import ObsidianVaultWriter
from app.services.projects import ProjectService


def test_obsidian_writer_atomic_write_and_append(temp_obsidian_vault: Path) -> None:
    writer = ObsidianVaultWriter(temp_obsidian_vault)

    # 1. Write new note
    target, sha1 = writer.write_note(
        "Projects/Alpha/NewDoc.md",
        "# New Document\nInitial content\n",
        expected_sha256="",
    )
    assert target.exists()
    assert target.read_text(encoding="utf-8") == "# New Document\nInitial content\n"
    assert sha1 == hashlib.sha256(b"# New Document\nInitial content\n").hexdigest()

    # 2. Append to existing note
    target2, sha2 = writer.append_note(
        "Projects/Alpha/NewDoc.md",
        "Appended note text.",
        expected_sha256=sha1,
    )
    assert target2 == target
    updated_content = target2.read_text(encoding="utf-8")
    assert "Initial content" in updated_content
    assert "Appended note text." in updated_content
    assert sha2 == hashlib.sha256(updated_content.encode("utf-8")).hexdigest()

    # Verify no leftover .tmp files
    tmp_files = list(temp_obsidian_vault.rglob("*.tmp"))
    assert len(tmp_files) == 0


def test_obsidian_writer_sha256_optimistic_locking(temp_obsidian_vault: Path) -> None:
    writer = ObsidianVaultWriter(temp_obsidian_vault)
    overview_path = temp_obsidian_vault / "Projects" / "Alpha" / "Overview.md"
    current_sha = hashlib.sha256(overview_path.read_bytes()).hexdigest()

    # Conflict 1: New file expected, but file already exists
    with pytest.raises(ConflictError, match="already exists concurrently"):
        writer.write_note(
            "Projects/Alpha/Overview.md",
            "# Overwrite",
            expected_sha256="",
        )

    # Conflict 2: Stale expected hash (concurrency drift)
    stale_sha = "0" * 64
    with pytest.raises(ConflictError, match="Concurrent modification conflict"):
        writer.write_note(
            "Projects/Alpha/Overview.md",
            "# Overwrite with stale hash",
            expected_sha256=stale_sha,
        )

    # Valid write with matching expected_sha256
    _, new_sha = writer.write_note(
        "Projects/Alpha/Overview.md",
        "# Updated Overview\nFresh content\n",
        expected_sha256=current_sha,
    )
    assert overview_path.read_text(encoding="utf-8") == "# Updated Overview\nFresh content\n"
    assert new_sha == hashlib.sha256(b"# Updated Overview\nFresh content\n").hexdigest()


def test_obsidian_writer_blocks_path_escapes_and_parent_symlinks(
    temp_obsidian_vault: Path,
    tmp_path: Path,
) -> None:
    writer = ObsidianVaultWriter(temp_obsidian_vault)

    # 1. Relative path escape
    with pytest.raises(SecurityViolationError):
        writer.write_note("../outside.md", "# Evil")

    # 2. Blocked protected directories
    for blocked in (".obsidian/pwn.md", ".git/evil.md", ".trash/bad.md", ".dotfile.md"):
        with pytest.raises(SecurityViolationError):
            writer.write_note(blocked, "# Blocked")

    # 3. Non-markdown file
    with pytest.raises(SecurityViolationError):
        writer.write_note("Projects/Alpha/payload.sh", "#!/bin/sh\n")

    # 4. Parent directory symlink escape
    outside_dir = tmp_path / "outside_jail"
    outside_dir.mkdir(parents=True, exist_ok=True)
    symlink_dir = temp_obsidian_vault / "Projects" / "EscapeDir"
    try:
        os.symlink(outside_dir, symlink_dir, target_is_directory=True)
    except OSError:
        pass
    else:
        with pytest.raises(SecurityViolationError):
            writer.write_note("Projects/EscapeDir/evil.md", "# Symlink Escape")


def test_approval_service_rollback_on_concurrency_conflict(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_obsidian_vault: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha", obsidian_path="Projects/Alpha"
    )
    svc = ApprovalService(db_conn, vault_root=temp_obsidian_vault)

    decisions_path = temp_obsidian_vault / "Projects" / "Alpha" / "Decisions.md"
    orig_bytes = decisions_path.read_bytes()
    initial_sha = hashlib.sha256(orig_bytes).hexdigest()

    # Create proposal with initial expected_sha256
    ap = svc.propose(
        project_id=proj.id,
        proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
        payload={
            "rel_path": "Projects/Alpha/Decisions.md",
            "content": "# Proposed Change\nNew decision text\n",
            "expected_sha256": initial_sha,
        },
    )
    assert ap.status == ApprovalStatus.PENDING

    # Concurrent external edit to the file on disk before human approval
    decisions_path.write_text("# Decisions\nConcurrent external change\n", encoding="utf-8")

    # Attempt to approve: must raise ConflictError and rollback
    with pytest.raises(ConflictError, match="Concurrent modification conflict"):
        svc.approve(ap.id, reviewer_note="Looks good")

    # Approval MUST remain PENDING and unexecuted after rollback
    refreshed = svc.get_approval(ap.id)
    assert refreshed.status == ApprovalStatus.PENDING
    assert refreshed.executed_at is None
    assert refreshed.decided_at is None

    # Disk file remains undisturbed with the concurrent change
    assert decisions_path.read_text(encoding="utf-8") == "# Decisions\nConcurrent external change\n"


def test_approval_service_executes_propose_plan_to_tasks(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_obsidian_vault: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha"
    )
    svc = ApprovalService(db_conn, vault_root=temp_obsidian_vault)

    plan_ap = svc.propose(
        project_id=proj.id,
        proposal_type=ProposalType.PROPOSE_PLAN,
        payload={
            "title": "Migrate Database",
            "description": "Clean migration strategy",
            "steps": [
                {"title": "Step 1: Backup DB", "description": "Export SQLite snapshot"},
                {"title": "Step 2: Apply schema", "description": "Run init_db"},
                "Step 3: Verify foreign keys",
            ],
        },
    )
    assert plan_ap.status == ApprovalStatus.PENDING

    approved = svc.approve(plan_ap.id, reviewer_note="Plan approved")
    assert approved.status == ApprovalStatus.APPROVED
    assert approved.executed_at is not None

    # Verify tasks were created
    tasks = db_conn.execute("SELECT title, description, source_approval_id FROM tasks WHERE project_id = ? ORDER BY id ASC", (proj.id,)).fetchall()
    assert len(tasks) == 3
    assert tasks[0]["title"] == "Step 1: Backup DB"
    assert tasks[0]["description"] == "Export SQLite snapshot"
    assert tasks[0]["source_approval_id"] == plan_ap.id
    assert tasks[2]["title"] == "Step 3: Verify foreign keys"

    # Verify plan note was created
    notes = db_conn.execute("SELECT title, content, source_approval_id FROM notes WHERE project_id = ?", (proj.id,)).fetchall()
    assert len(notes) == 1
    assert notes[0]["title"] == "Migrate Database"
    assert notes[0]["source_approval_id"] == plan_ap.id


def test_approval_service_optional_human_payload_editing(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_obsidian_vault: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha"
    )
    svc = ApprovalService(db_conn, vault_root=temp_obsidian_vault)

    ap = svc.propose(
        project_id=proj.id,
        proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
        payload={
            "rel_path": "Projects/Alpha/ReviewerEdit.md",
            "content": "# Agent text",
            "expected_sha256": "",
        },
    )

    # Reviewer edits the content before approving
    approved = svc.approve(
        ap.id,
        reviewer_note="Edited before merging",
        edited_content="# Human-edited text\nHigh quality content\n",
    )
    assert approved.status == ApprovalStatus.APPROVED
    target = temp_obsidian_vault / "Projects" / "Alpha" / "ReviewerEdit.md"
    assert target.exists()
    assert target.read_text(encoding="utf-8") == "# Human-edited text\nHigh quality content\n"


def test_diff_preview_generation_and_drift_detection(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_obsidian_vault: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha", obsidian_path="Projects/Alpha"
    )
    svc = ApprovalService(db_conn, vault_root=temp_obsidian_vault)

    # Proposal on Overview.md
    overview_path = temp_obsidian_vault / "Projects" / "Alpha" / "Overview.md"
    cur_sha = hashlib.sha256(overview_path.read_bytes()).hexdigest()

    ap1 = svc.propose(
        project_id=proj.id,
        proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
        payload={
            "rel_path": "Projects/Alpha/Overview.md",
            "content": "# Alpha Overview\nUpdated companion description.\nExtra line.\n",
            "expected_sha256": cur_sha,
        },
    )

    # 1. Build approval views without drift
    views = build_approval_views([ap1], temp_obsidian_vault)
    assert len(views) == 1
    assert views[0].has_drift is False
    assert views[0].diff is not None
    assert "+" in views[0].diff
    assert "-" in views[0].diff

    # 2. Induce drift by editing Overview.md
    overview_path.write_text("# Drifted Overview\nExternal change\n", encoding="utf-8")
    views_drift = build_approval_views([ap1], temp_obsidian_vault)
    assert views_drift[0].has_drift is True
    assert "drifted" in views_drift[0].drift_warning.lower()


def test_approvals_http_route_diff_and_edit_approve(
    settings: Settings,
    temp_obsidian_vault: Path,
) -> None:
    app = create_app(settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")
    client.get("/")  # bootstrap session cookie
    origin_headers = {"Origin": f"http://127.0.0.1:{settings.port}"}
    htmx_headers = {**origin_headers, "HX-Request": "true"}

    # Register project
    r_proj = client.post(
        "/projects",
        json={"name": "Alpha", "repo_path": "$CODE_ROOT/alpha", "obsidian_path": "Projects/Alpha"},
        headers={**origin_headers, "Accept": "application/json"},
    )
    assert r_proj.status_code == 201
    p_id = r_proj.json()["id"]

    # Submit Obsidian proposal
    r_prop = client.post(
        "/approvals",
        json={
            "project_id": p_id,
            "proposal_type": "write_obsidian_note",
            "payload": {
                "rel_path": "Projects/Alpha/HTTPNote.md",
                "content": "# Draft note\nTo be edited by reviewer",
                "expected_sha256": "",
            },
        },
        headers={**origin_headers, "Accept": "application/json"},
    )
    assert r_prop.status_code == 201
    ap_id = r_prop.json()["id"]

    # HTMX approval list view includes diff
    r_list = client.get("/approvals", headers=htmx_headers)
    assert r_list.status_code == 200
    assert "Diff preview" in r_list.text
    assert "HTTPNote.md" in r_list.text

    # Approve with edited_content form submission
    r_approve = client.post(
        f"/approvals/{ap_id}/approve",
        data={
            "reviewer_note": "Approved with fixes",
            "edited_content": "# Final Note Content\nEdited via UI",
        },
        headers=htmx_headers,
    )
    assert r_approve.status_code == 200
    assert "APPROVED" in r_approve.text

    # Verify physical file written to vault has the edited content
    target_file = temp_obsidian_vault / "Projects" / "Alpha" / "HTTPNote.md"
    assert target_file.exists()
    assert target_file.read_text(encoding="utf-8") == "# Final Note Content\nEdited via UI"
