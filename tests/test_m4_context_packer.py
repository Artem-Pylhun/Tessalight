"""Stage 2 tests: Milestone M4 ContextPacker service, untrusted boundary framing, and size capping."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from app.config import Settings
from app.models import TaskStatus, WorkItemKind
from app.services.context_packer import ContextPacker, UNTRUSTED_CONTENT_WARNING
from app.services.projects import ProjectService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


def test_context_pack_contains_all_sections_and_untrusted_framing(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    # 1. Register project with git repo and obsidian notes
    proj = ProjectService(db_conn, settings).register_project(
        name="Packer Alpha",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Alpha",
        default_branch="main",
    )

    # 2. Create work item and allocate worktree
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(
        project_id=proj.id,
        title="Add feature with context",
        description="Goal: test context packer",
        kind=WorkItemKind.FEATURE,
    )
    wt_svc = WorktreeService(db_conn, settings)
    wi = wt_svc.ensure_worktree(wi.id)

    # 3. Add open tasks
    tasks_svc = TaskService(db_conn)
    t1 = tasks_svc.create_task(
        project_id=proj.id,
        work_item_id=wi.id,
        title="Task 1 for work item",
        description="Detailed description",
    )
    t2 = tasks_svc.create_task(
        project_id=proj.id,
        work_item_id=None,
        title="General project task",
        description="Not tied to work item",
    )

    packer = ContextPacker(db_conn, settings)
    pack = packer.build_context_pack(proj.id, work_item_id=wi.id)

    # Verify framing
    assert pack["system_framing"]["security_notice"] == UNTRUSTED_CONTENT_WARNING
    assert pack["system_framing"]["project_name"] == "Packer Alpha"
    assert pack["system_framing"]["default_branch"] == "main"

    # Verify work item
    assert pack["work_item"]["id"] == wi.id
    assert pack["work_item"]["title"] == "Add feature with context"
    assert pack["work_item"]["worktree_path"] == wi.worktree_path

    # Verify worktree git status
    wt_stat = pack["worktree_git_status"]
    assert wt_stat is not None
    assert wt_stat["branch_name"] == wi.branch_name
    assert wt_stat["exists"] is True

    # Verify tasks
    open_task_ids = [t["id"] for t in pack["open_tasks"]]
    assert t1.id in open_task_ids
    assert t2.id in open_task_ids
    # Task 1 for this work item comes first
    assert open_task_ids[0] == t1.id

    # Verify Obsidian notes
    notes = pack["untrusted_obsidian_notes"]
    assert len(notes) >= 3
    note_titles = [n["title"] for n in notes]
    assert "Alpha Overview" in note_titles
    assert "Decisions" in note_titles
    assert "Findings" in note_titles


def test_context_pack_redacts_secrets_in_notes_and_work_item(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Packer Secret",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Alpha",
    )

    api_key = "sk-live-abcdef1234567890abcdef"
    jwt_token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"

    # Add secret note to vault
    secret_note = temp_obsidian_vault / "Projects" / "Alpha" / "Overview.md"
    secret_note.write_text(
        f"# Secret Project\nAPI key: {api_key}\nJWT: {jwt_token}\n",
        encoding="utf-8",
    )

    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id,
        title="Check redaction",
        description=f"Use key {api_key} carefully",
    )

    packer = ContextPacker(db_conn, settings)
    pack = packer.build_context_pack(proj.id, work_item_id=wi.id)

    pack_json = json.dumps(pack)
    assert api_key not in pack_json
    assert jwt_token not in pack_json
    assert "[REDACTED]" in pack_json


def test_context_pack_size_capping_and_deterministic_truncation(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Packer Size",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Alpha",
    )

    # Create very large notes to exceed a tight budget
    large_note = temp_obsidian_vault / "Projects" / "Alpha" / "Overview.md"
    large_note.write_text("# Overview\n" + ("Lorem ipsum dolor sit amet. " * 500), encoding="utf-8")

    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id,
        title="Big context item",
        description="Large description " * 100,
    )

    tight_cap = 1024  # 1 KB cap
    packer = ContextPacker(db_conn, settings)
    pack = packer.build_context_pack(proj.id, work_item_id=wi.id, max_bytes=tight_cap)

    encoded_bytes = len(json.dumps(pack, ensure_ascii=False).encode("utf-8"))
    assert encoded_bytes <= tight_cap
