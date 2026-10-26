"""Unit tests for Visual 3-Way Conflict Resolver in isolated worktrees."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from app.config import Settings
from app.models import ActorType, WorkItemKind, WorkItemStatus
from app.services import SecurityViolationError, ValidationError
from app.services.git_info import run_git
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


def test_conflict_inspection_and_resolution(tmp_path: Path, settings: Settings) -> None:
    # 1. Initialize a clean git repo
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_path), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "--allow-empty", "-m", "Initial commit"],
        cwd=str(repo_path),
        check=True,
        capture_output=True,
    )

    # Base file
    hello_file = repo_path / "hello.txt"
    hello_file.write_text("line 1\nline 2: base\nline 3\n", encoding="utf-8")
    subprocess.run(["git", "add", "hello.txt"], cwd=str(repo_path), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-m", "Add base file"],
        cwd=str(repo_path),
        check=True,
        capture_output=True,
    )

    # 2. Register project and work item
    from app.db import connect_db, init_db

    db_path = tmp_path / "test.db"
    conn = connect_db(db_path)
    init_db(conn)

    proj_svc = ProjectService(conn, settings)
    project = proj_svc.register_project(
        name="ConflictTest",
        repo_path=str(repo_path),
        default_branch="main",
        focus=True,
    )

    wi_svc = WorkItemService(conn)
    item = wi_svc.create_work_item(
        project_id=project.id,
        title="Conflict Feature",
        kind=WorkItemKind.FEATURE,
    )

    wt_svc = WorktreeService(conn, settings)
    wi = wt_svc.ensure_worktree(item.id)
    wt_path = Path(wi.worktree_path)

    # 3. Create conflicting change in worktree branch
    wt_file = wt_path / "hello.txt"
    wt_file.write_text("line 1\nline 2: worktree changes\nline 3\n", encoding="utf-8")
    subprocess.run(["git", "add", "hello.txt"], cwd=str(wt_path), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-m", "Worktree change"],
        cwd=str(wt_path),
        check=True,
        capture_output=True,
    )

    # 4. Create conflicting change on main branch in primary repo
    hello_file.write_text("line 1\nline 2: main conflicting changes\nline 3\n", encoding="utf-8")
    subprocess.run(["git", "add", "hello.txt"], cwd=str(repo_path), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-m", "Main change"],
        cwd=str(repo_path),
        check=True,
        capture_output=True,
    )

    # 5. Sync worktree with main -> Conflict must be detected!
    sync_res = wt_svc.sync_worktree_with_main(item.id)
    assert sync_res["has_conflict"] is True
    assert "hello.txt" in sync_res["conflicted_files"]

    # 6. Inspect conflict details
    conflicts = wt_svc.inspect_worktree_conflicts(item.id)
    assert conflicts["in_conflict"] is True
    assert conflicts["count"] == 1
    assert conflicts["conflicted_files"][0]["path"] == "hello.txt"
    assert conflicts["conflicted_files"][0]["conflict_count"] >= 1

    # 7. Non-human actor must be rejected
    with pytest.raises(SecurityViolationError):
        wt_svc.resolve_worktree_file_conflict(item.id, "hello.txt", "ours", actor=ActorType.AGENT)

    # 8. Human resolves conflict keeping 'ours' (worktree version)
    res = wt_svc.resolve_worktree_file_conflict(item.id, "hello.txt", "ours", actor=ActorType.HUMAN)
    assert res["success"] is True
    assert res["resolved_file"] == "hello.txt"
    assert res["resolution"] == "ours"
    assert res["all_resolved"] is True
    assert res["committed"] is True

    # After resolution, no active conflicts remain
    conflicts_after = wt_svc.inspect_worktree_conflicts(item.id)
    assert conflicts_after["in_conflict"] is False

    # Verify content on disk in worktree matches worktree version
    resolved_text = wt_file.read_text(encoding="utf-8")
    assert "worktree changes" in resolved_text
    assert "<<<<<<<" not in resolved_text
