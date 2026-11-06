"""Tests for Team Remote Sync, Context Pinning, and Repository Handoff Automation."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess

import pytest

from app.config import Settings
from app.models import ActorType, ApprovalStatus, WorkItemStatus
from app.services import SecurityViolationError
from app.services.approvals import ApprovalService
from app.services.context_packer import ContextPacker
from app.services.git_info import assert_safe_git_args, run_git
from app.services.handoffs import HandoffService
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


def _git_run(cwd: Path, *args: str) -> None:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        shell=False,
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.returncode == 0


def test_safe_human_push_guard() -> None:
    # 1. Automatic push without human flag is forbidden
    with pytest.raises(SecurityViolationError, match="Forbidden Git subcommand 'push'"):
        assert_safe_git_args(["push", "origin", "main"])

    # 2. Force push is permanently forbidden even with human flag
    with pytest.raises(SecurityViolationError, match="Forbidden destructive force push"):
        assert_safe_git_args(["push", "--force", "origin", "main"], allow_human_push=True)

    with pytest.raises(SecurityViolationError, match="Forbidden destructive force push"):
        assert_safe_git_args(["push", "-f", "origin", "main"], allow_human_push=True)

    # 3. Standard human-authorized push is permitted
    safe_push = assert_safe_git_args(
        ["push", "-u", "origin", "wi/3-feature"], allow_human_push=True
    )
    assert safe_push == ["push", "-u", "origin", "wi/3-feature"]


def test_context_pinning_and_packer(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="PinProject", repo_path="$CODE_ROOT/alpha-app"
    )
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(project_id=proj.id, title="Refactor Auth")

    # Write target files into the repository
    (temp_git_repo / "auth.py").write_text("SECRET_TOKEN = 'test123'\ndef auth():\n    return True\n", encoding="utf-8")
    (temp_git_repo / "routes.py").write_text("def index():\n    return 'ok'\n", encoding="utf-8")

    # 1. Pin files to work item
    wi = wi_svc.pin_file(wi.id, "auth.py")
    wi = wi_svc.pin_file(wi.id, "routes.py")
    assert "auth.py" in wi.pinned_files
    assert "routes.py" in wi.pinned_files

    # 2. Unpin one file
    wi = wi_svc.unpin_file(wi.id, "routes.py")
    assert "auth.py" in wi.pinned_files
    assert "routes.py" not in wi.pinned_files

    # 3. Verify ContextPacker loads pinned file content with secret redaction
    packer = ContextPacker(db_conn, settings)
    pack = packer.build_context_pack(proj.id, work_item_id=wi.id)
    assert "pinned_files" in pack
    assert len(pack["pinned_files"]) == 1
    pinned_entry = pack["pinned_files"][0]
    assert pinned_entry["path"] == "auth.py"
    assert "def auth():" in pinned_entry["content"]
    assert "test123" not in pinned_entry["content"]  # Redacted secret


def test_handoff_creation_and_sync_to_repo_docs(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="HandoffProject", repo_path="$CODE_ROOT/alpha-app", obsidian_path="Projects/HandoffProject"
    )
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(project_id=proj.id, title="Feature With Handoff")

    # 1. Create end-session handoff
    handoff_svc = HandoffService(db_conn, settings)
    result = handoff_svc.create_handoff(
        project_id=proj.id,
        work_item_id=wi.id,
        custom_notes="Completed initial implementation of auth module.",
        next_steps=["Add integration tests", "Review with team"],
    )
    assert result.handoff_approval is not None
    assert "Completed initial implementation" in result.note_content
    assert "- Add integration tests" in result.note_content

    # 2. Approve handoff note
    approvals = ApprovalService(db_conn, vault_root=settings.vault_root)
    approved = approvals.approve(result.handoff_approval.id, reviewer_note="Looks great")
    assert approved.status == ApprovalStatus.APPROVED

    # 3. Mirror approved handoff into repo docs/handoffs/ for team visibility
    synced_path = handoff_svc.sync_approved_handoff_to_repo(approved.id)
    assert synced_path.exists()
    assert synced_path.parent == (temp_git_repo / "docs" / "handoffs")
    assert "Completed initial implementation" in synced_path.read_text(encoding="utf-8")


def test_push_and_fetch_worktree_branch_lifecycle(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    from unittest.mock import patch

    proj = ProjectService(db_conn, settings).register_project(
        name="RemoteSyncProj", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, settings)

    wi = wi_svc.create_work_item(project_id=proj.id, title="Branch To Push")
    wi = wt_svc.ensure_worktree(wi.id)
    wt_path = Path(wi.worktree_path)  # type: ignore[arg-type]

    # Commit a feature in the worktree
    (wt_path / "feature.py").write_text("print('team feature')\n", encoding="utf-8")
    _git_run(wt_path, "add", "feature.py")
    _git_run(wt_path, "-c", "user.name=Dev", "-c", "user.email=d@local", "commit", "-m", "Add feature.py")

    # 1. Test safe push with mock subprocess execution (to avoid MSYS2 NtCreateDirectoryObject in sandbox)
    with patch("app.services.worktrees.run_git") as mock_run_git:
        def _mock_push_git(path, args, **kwargs):
            if "remote" in args:
                return subprocess.CompletedProcess(args=args, returncode=0, stdout="origin\n", stderr="")
            return subprocess.CompletedProcess(args=args, returncode=0, stdout="Everything up-to-date", stderr="")
        mock_run_git.side_effect = _mock_push_git
        push_res = wt_svc.push_worktree_branch(wi.id, remote="origin")
        assert push_res["success"] is True
        assert push_res["branch_name"] == wi.branch_name

        # Verify allow_human_push was explicitly passed
        call_kwargs = mock_run_git.call_args[1]
        assert call_kwargs.get("allow_human_push") is True

    # 2. Test fetch remote
    with patch("app.services.worktrees.run_git") as mock_run_git:
        mock_run_git.return_value = subprocess.CompletedProcess(
            args=["git", "fetch"], returncode=0, stdout="Fetched from origin", stderr=""
        )
        fetch_res = wt_svc.fetch_remote(proj.id, remote="origin")
        assert fetch_res["success"] is True
