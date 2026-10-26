"""Tests for 1-Click PR Review Diff and Safe Human Merge with Worktree & Branch Cleanup."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import subprocess

import pytest
from starlette.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import ActorType, WorkItemStatus
from app.services import ConflictError, SecurityViolationError
from app.services.git_info import inspect_git_repo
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


def test_get_worktree_diff_and_review(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, settings)

    wi = wi_svc.create_work_item(project_id=proj.id, title="Add math solver")
    wi = wt_svc.ensure_worktree(wi.id)
    wt_path = Path(wi.worktree_path)  # type: ignore[arg-type]

    # Commit a feature file in the isolated worktree
    (wt_path / "solver.py").write_text("def solve():\n    return 42\n", encoding="utf-8")
    _git_run(wt_path, "add", "solver.py")
    _git_run(wt_path, "-c", "user.name=Tester", "-c", "user.email=t@local", "commit", "-m", "Add solver.py")

    # Leave an uncommitted scratch file
    (wt_path / "scratch.txt").write_text("wip notes\n", encoding="utf-8")

    diff_data = wt_svc.get_worktree_diff(wi.id)
    assert diff_data["work_item_id"] == wi.id
    assert diff_data["branch_name"] == wi.branch_name
    assert diff_data["review"].ahead_commits == 1
    assert diff_data["review"].is_clean is False
    assert "scratch.txt" in diff_data["review"].dirty_files
    assert "def solve():" in diff_data["branch_diff"]
    assert diff_data["can_merge"] is True
    assert len(diff_data["commits"]) == 1
    assert diff_data["commits"][0].subject == "Add solver.py"


def test_merge_and_cleanup_worktree_success(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, settings)

    wi = wi_svc.create_work_item(project_id=proj.id, title="Implement login API")
    wi = wt_svc.ensure_worktree(wi.id)
    wt_path = Path(wi.worktree_path)  # type: ignore[arg-type]
    branch_name = wi.branch_name
    assert branch_name is not None

    # Write committed and uncommitted changes
    (wt_path / "login.py").write_text("def login(): pass\n", encoding="utf-8")
    _git_run(wt_path, "add", "login.py")
    _git_run(wt_path, "-c", "user.name=Tester", "-c", "user.email=t@local", "commit", "-m", "Add login.py")

    (wt_path / "auth_utils.py").write_text("def hash_token(): pass\n", encoding="utf-8")

    # Transition to IN_PROGRESS
    wi = wi_svc.transition_status(wi.id, WorkItemStatus.READY, actor=ActorType.HUMAN)
    wi = wi_svc.transition_status(wi.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)

    # Human confirms merge & cleanup
    result = wt_svc.merge_and_cleanup_worktree(wi.id, actor=ActorType.HUMAN)

    assert result["work_item_id"] == wi.id
    assert result["branch_deleted"] is True
    assert result["worktree_removed"] is True
    assert result["status"] == "DONE"

    # Verify primary repository received both files on main
    primary_snap = inspect_git_repo(temp_git_repo)
    assert primary_snap.branch == "main"
    assert (temp_git_repo / "login.py").exists()
    assert (temp_git_repo / "auth_utils.py").exists()

    # Verify isolated worktree folder was deleted
    assert not wt_path.exists()

    # Verify branch was safely deleted
    branch_check = subprocess.run(
        ["git", "show-ref", "--verify", f"refs/heads/{branch_name}"],
        cwd=str(temp_git_repo),
        shell=False,
        capture_output=True,
    )
    assert branch_check.returncode != 0

    # Verify work item is marked DONE
    updated = wi_svc.get_work_item(wi.id)
    assert updated.status == WorkItemStatus.DONE
    assert updated.worktree_path is None


def test_merge_and_cleanup_security_guard(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, settings)

    wi = wi_svc.create_work_item(project_id=proj.id, title="Autonomous merge attempt")
    wi = wt_svc.ensure_worktree(wi.id)

    # Agent cannot trigger merge & cleanup
    with pytest.raises(SecurityViolationError, match="Only a human actor"):
        wt_svc.merge_and_cleanup_worktree(wi.id, actor=ActorType.AGENT)


def test_merge_and_cleanup_conflict_aborts_safely(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, settings)

    wi = wi_svc.create_work_item(project_id=proj.id, title="Conflict test")
    wi = wt_svc.ensure_worktree(wi.id)
    wt_path = Path(wi.worktree_path)  # type: ignore[arg-type]

    # Edit src.py in worktree
    (wt_path / "src.py").write_text("BRANCH CODE\n", encoding="utf-8")
    _git_run(wt_path, "add", "src.py")
    _git_run(wt_path, "-c", "user.name=Tester", "-c", "user.email=t@local", "commit", "-m", "Branch edit")

    # Conflicting edit in primary repo
    (temp_git_repo / "src.py").write_text("MAIN CONFLICTING CODE\n", encoding="utf-8")
    _git_run(temp_git_repo, "add", "src.py")
    _git_run(temp_git_repo, "-c", "user.name=Tester", "-c", "user.email=t@local", "commit", "-m", "Main edit")

    # Merge must be aborted with ConflictError
    with pytest.raises(ConflictError, match="Merge conflict detected"):
        wt_svc.merge_and_cleanup_worktree(wi.id, actor=ActorType.HUMAN)

    # Primary repo remains on main with its commit intact
    primary_snap = inspect_git_repo(temp_git_repo)
    assert primary_snap.branch == "main"
    assert (temp_git_repo / "src.py").read_text(encoding="utf-8") == "MAIN CONFLICTING CODE\n"


def test_api_review_diff_and_merge_routes(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, settings)

    wi = wi_svc.create_work_item(project_id=proj.id, title="Web API feature")
    wi = wt_svc.ensure_worktree(wi.id)
    wt_path = Path(wi.worktree_path)  # type: ignore[arg-type]

    (wt_path / "api_test.py").write_text("print('test')\n", encoding="utf-8")
    _git_run(wt_path, "add", "api_test.py")
    _git_run(wt_path, "-c", "user.name=Tester", "-c", "user.email=t@local", "commit", "-m", "Add api_test.py")

    app = create_app(settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")
    # Bootstrap valid session cookie
    root_res = client.get("/")
    assert root_res.status_code == 200

    # 1. GET review-diff JSON
    res_json = client.get(
        f"/work-items/{wi.id}/review-diff",
        headers={"Accept": "application/json"},
    )
    assert res_json.status_code == 200
    data = res_json.json()
    assert data["ahead_commits"] == 1
    assert data["can_merge"] is True
    assert "print('test')" in data["branch_diff"]

    # 2. GET review-diff HTMX partial
    res_html = client.get(
        f"/work-items/{wi.id}/review-diff",
        headers={"HX-Request": "true", "Accept": "text/html"},
    )
    assert res_html.status_code == 200
    assert "pr-review-container" in res_html.text
    assert "Merge into Main &amp; Cleanup" in res_html.text

    # 3. POST merge
    merge_res = client.post(
        f"/work-items/{wi.id}/merge",
        headers={
            "HX-Request": "true",
            "Origin": f"http://127.0.0.1:{settings.port}",
        },
        data={"actor": "human"},
    )
    assert merge_res.status_code == 200

    # Verify work item is now DONE in DB
    updated = wi_svc.get_work_item(wi.id)
    assert updated.status == WorkItemStatus.DONE
