"""Stage 7 tests: Git worktree isolation, read-only merge preview, and safe cleanup."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import subprocess

import pytest

from app.config import Settings
from app.models import ActorType, SessionKind
from app.services import ConflictError, SecurityViolationError
from app.services.git_info import inspect_git_repo
from app.services.projects import ProjectService
from app.services.sessions import SessionService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


def _git_raw(cwd: Path, *args: str) -> None:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        shell=False,
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.returncode == 0


def test_parallel_worktrees_keep_primary_checkout_on_default_branch(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, settings)

    wi1 = wi_svc.create_work_item(project_id=proj.id, title="Add auth middleware")
    wi2 = wi_svc.create_work_item(project_id=proj.id, title="Add CLI doctor")

    wi1 = wt_svc.ensure_worktree(wi1.id)
    wi2 = wt_svc.ensure_worktree(wi2.id)

    assert wi1.branch_name == f"wi/{wi1.id}-add-auth-middleware"
    assert wi2.branch_name == f"wi/{wi2.id}-add-cli-doctor"
    assert wi1.worktree_path is not None and wi2.worktree_path is not None
    assert Path(wi1.worktree_path) != Path(wi2.worktree_path)
    assert Path(wi1.worktree_path).exists()
    assert Path(wi2.worktree_path).exists()

    # Primary repository checkout MUST still be on 'main'
    primary_snap = inspect_git_repo(temp_git_repo)
    assert primary_snap.branch == "main"

    # Calling ensure_worktree again is idempotent
    wi1_again = wt_svc.ensure_worktree(wi1.id)
    assert wi1_again.worktree_path == wi1.worktree_path


def test_worktree_review_cleanup_guards_and_no_branch_deletion(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, settings)

    wi = wi_svc.create_work_item(project_id=proj.id, title="Implement feature")
    wi = wt_svc.ensure_worktree(wi.id)
    wt_path = Path(wi.worktree_path)  # type: ignore[arg-type]

    # Commit a change inside the isolated worktree
    (wt_path / "feature.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git_raw(wt_path, "add", "feature.py")
    _git_raw(wt_path, "commit", "-m", "Add feature.py")

    review = wt_svc.inspect_worktree_review(wi.id)
    assert review.exists is True
    assert review.is_clean is True
    assert review.ahead_commits == 1
    assert review.is_merged_into_default is False
    assert review.has_potential_conflicts is False
    assert "feature.py" in review.diff_stat

    # Unmerged worktree CANNOT be removed without force_discard
    with pytest.raises(ConflictError, match="not merged"):
        wt_svc.remove_worktree(wi.id)

    # Non-human CANNOT force_discard
    with pytest.raises(SecurityViolationError, match="Only a human"):
        wt_svc.remove_worktree(wi.id, force_discard=True, actor=ActorType.AGENT)

    # Active CODING session blocks worktree removal even if force_discard=True
    sess = SessionService(db_conn).start_session(
        project_id=proj.id,
        work_item_id=wi.id,
        session_kind=SessionKind.CODING,
        working_directory=str(wt_path),
    )
    with pytest.raises(ConflictError, match="CODING session"):
        wt_svc.remove_worktree(wi.id, force_discard=True)
    SessionService(db_conn).end_session(sess.id)

    # Human manually merges branch in primary repo (simulating human review & merge)
    assert wi.branch_name is not None
    _git_raw(temp_git_repo, "merge", "--ff-only", wi.branch_name)

    review_after_human_merge = wt_svc.inspect_worktree_review(wi.id)
    assert review_after_human_merge.is_merged_into_default is True

    # Dirty file still blocks cleanup until clean
    (wt_path / "scratch.tmp").write_text("temp", encoding="utf-8")
    with pytest.raises(ConflictError, match="dirty"):
        wt_svc.remove_worktree(wi.id)
    (wt_path / "scratch.tmp").unlink()

    # Clean + merged worktree removes cleanly while keeping the branch ref intact
    cleaned_wi = wt_svc.remove_worktree(wi.id)
    assert cleaned_wi.worktree_path is None
    assert not wt_path.exists()

    # Verify Tessella did NOT delete the branch
    branch_still_exists = subprocess.run(
        ["git", "show-ref", "--verify", f"refs/heads/{wi.branch_name}"],
        cwd=str(temp_git_repo),
        shell=False,
        capture_output=True,
        check=False,
    )
    assert branch_still_exists.returncode == 0
