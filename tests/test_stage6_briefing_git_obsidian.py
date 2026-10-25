"""Stage 6 tests: deterministic Git inspection and read-only path-jailed Obsidian briefing reader."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3

import pytest

from app.config import Settings
from app.services import SecurityViolationError
from app.services.briefing import BriefingService
from app.services.git_info import (
    assert_safe_git_args,
    inspect_git_repo,
    run_git,
    validate_git_ref,
)
from app.services.obsidian import ObsidianBriefingReader
from app.services.projects import ProjectService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService


def test_git_runner_blocks_unsafe_commands_and_inspects_repo(
    temp_git_repo: Path,
) -> None:
    # Unsafe Git subcommands and flags are blocked before execution
    for forbidden in (
        ["merge", "feature-x"],
        ["rebase", "main"],
        ["push", "origin", "main"],
        ["branch", "-d", "old"],
        ["branch", "-D", "old"],
        ["branch", "--delete", "old"],
        ["reset", "--hard", "HEAD~1"],
        ["clean", "-fd"],
    ):
        with pytest.raises(SecurityViolationError):
            assert_safe_git_args(forbidden)
        with pytest.raises(SecurityViolationError):
            run_git(temp_git_repo, forbidden)

    # Option injection on git refs is rejected
    with pytest.raises(SecurityViolationError):
        validate_git_ref("--upload-pack=evil")

    snap_clean = inspect_git_repo(temp_git_repo)
    assert snap_clean.available is True
    assert snap_clean.branch == "main"
    assert len(snap_clean.head_sha) == 40
    assert snap_clean.is_dirty is False
    assert snap_clean.recent_commits[0].subject == "Initial commit"

    # Modify working tree to verify dirty detection
    (temp_git_repo / "untracked.txt").write_text("dirty\n", encoding="utf-8")
    snap_dirty = inspect_git_repo(temp_git_repo)
    assert snap_dirty.is_dirty is True
    assert "untracked.txt" in snap_dirty.dirty_files


def test_obsidian_reader_blocks_escapes_dotfiles_protected_dirs_and_non_md(
    temp_obsidian_vault: Path, tmp_path: Path
) -> None:
    reader = ObsidianBriefingReader(temp_obsidian_vault)

    # Valid Markdown note reads cleanly
    overview = reader.read_note("Projects/Alpha/Overview.md", category="overview")
    assert overview.title == "Alpha Overview"
    assert "companion test project" in overview.preview

    # Path traversal outside vault is blocked
    outside_file = tmp_path / "outside.md"
    outside_file.write_text("# Secret outside\n", encoding="utf-8")
    with pytest.raises(SecurityViolationError):
        reader.read_note("../outside.md")
    with pytest.raises(SecurityViolationError):
        reader.read_note("Projects/Alpha/../../../outside.md")
    with pytest.raises(SecurityViolationError):
        reader.read_note(str(outside_file))

    # Protected folders and dotfiles are blocked
    for blocked_path in (
        ".obsidian/workspace.json",
        ".obsidian/hack.md",
        ".git/config.md",
        ".trash/deleted.md",
        ".secret.md",
        "Projects/.hidden/note.md",
        "Projects/Alpha/.env.md",
    ):
        with pytest.raises(SecurityViolationError):
            reader.read_note(blocked_path)

    # Non-Markdown files are blocked
    with pytest.raises(SecurityViolationError):
        reader.read_note("Projects/Alpha/binary.txt")

    # Symlink escape test (if OS privileges allow creating symlink in test env)
    symlink_path = temp_obsidian_vault / "Projects" / "Alpha" / "escape_link.md"
    try:
        os.symlink(outside_file, symlink_path)
    except OSError:
        pass
    else:
        with pytest.raises(SecurityViolationError):
            reader.read_note("Projects/Alpha/escape_link.md")


def test_deterministic_project_briefing_combines_git_sqlite_and_obsidian(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    assert temp_git_repo.exists() and temp_obsidian_vault.exists()

    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Alpha",
    )
    WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="Build briefing reader"
    )
    TaskService(db_conn).create_task(
        project_id=proj.id, title="Check recent commits"
    )

    briefing_svc = BriefingService(db_conn, settings)
    briefing = briefing_svc.build_briefing(proj.id, record_run=True)

    assert briefing.git.available is True
    assert briefing.git.branch == "main"
    assert len(briefing.active_work_items) == 1
    assert len(briefing.open_tasks) == 1

    categories = [n.category for n in briefing.obsidian.notes]
    assert "overview" in categories
    assert "decision" in categories
    assert "finding" in categories
    assert "handoff" in categories

    # Latest handoff (2026-10-25) comes before older handoff (2026-10-24)
    handoff_paths = [n.rel_path for n in briefing.obsidian.notes if n.category == "handoff"]
    assert handoff_paths[0].endswith("2026-10-25-handoff.md")
