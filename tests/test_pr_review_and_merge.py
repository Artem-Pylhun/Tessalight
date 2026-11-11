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




def _git_out(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args], cwd=str(cwd), shell=False, capture_output=True, text=True, check=False
    )
    return res.stdout.strip()


def _branch_exists(repo: Path, branch: str) -> bool:
    return (
        subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=str(repo),
            shell=False,
        ).returncode
        == 0
    )


def _human_merge(repo: Path, branch: str) -> None:
    """What the human does in their own terminal (tests only; Tessella never does this)."""
    _git_run(
        repo,
        "-c", "user.name=Human", "-c", "user.email=h@local",
        "merge", "--no-ff", branch, "-m", f"Merge {branch}",
    )


def _review_item(
    db_conn: sqlite3.Connection,
    settings: Settings,
    title: str,
    *,
    commit_file: str | None = "login.py",
    to_review: bool = True,
):
    """Project + work item with a worktree, one committed file, optionally READY_FOR_REVIEW."""
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", default_branch="main", focus=True
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, settings)
    wi = wt_svc.ensure_worktree(wi_svc.create_work_item(project_id=proj.id, title=title).id)
    wt_path = Path(wi.worktree_path)  # type: ignore[arg-type]
    if commit_file:
        (wt_path / commit_file).write_text("def login(): pass\n", encoding="utf-8")
        _git_run(wt_path, "add", commit_file)
        _git_run(wt_path, "-c", "user.name=Tester", "-c", "user.email=t@local", "commit", "-m", "Add file")
    if to_review:
        wi_svc.transition_status(wi.id, WorkItemStatus.READY, actor=ActorType.HUMAN)
        wi_svc.transition_status(wi.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)
        wi_svc.transition_status(wi.id, WorkItemStatus.READY_FOR_REVIEW, actor=ActorType.HUMAN)
    return wi, wt_path, wi_svc, wt_svc


@pytest.fixture
def git_spy(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record every argv passed to run_git by the worktree service."""
    import app.services.worktrees as wt_mod

    calls: list[list[str]] = []
    real = wt_mod.run_git

    def spy(repo_path, args, **kwargs):
        calls.append([str(a) for a in args])
        return real(repo_path, args, **kwargs)

    monkeypatch.setattr(wt_mod, "run_git", spy)
    return calls


def _merge_subcommands(calls: list[list[str]]) -> list[list[str]]:
    # "merge-base" / "merge-tree" are read-only and are different subcommands.
    return [c for c in calls if "merge" in c]


def test_confirm_merged_success_after_human_merge(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    git_spy: list[list[str]],
) -> None:
    wi, wt_path, wi_svc, wt_svc = _review_item(db_conn, settings, "Implement login API")
    branch_name = wi.branch_name
    assert branch_name is not None
    _human_merge(temp_git_repo, branch_name)

    result = wt_svc.merge_and_cleanup_worktree(wi.id, actor=ActorType.HUMAN)

    assert result["status"] == "DONE"
    assert result["branch_deleted"] is True
    assert result["worktree_removed"] is True
    assert result["warnings"] == []
    assert not wt_path.exists()
    assert not _branch_exists(temp_git_repo, branch_name)
    assert (temp_git_repo / "login.py").exists()  # from the human's merge, not Tessella's
    assert _git_out(temp_git_repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    updated = wi_svc.get_work_item(wi.id)
    assert updated.status == WorkItemStatus.DONE
    assert updated.worktree_path is None
    # Tessella never invoked a merge, never forced removal, never used -D
    assert _merge_subcommands(git_spy) == []
    assert not any("--force" in c or "-D" in c for c in git_spy)


def test_confirm_merged_refused_when_branch_not_merged(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    git_spy: list[list[str]],
) -> None:
    wi, wt_path, wi_svc, wt_svc = _review_item(db_conn, settings, "Unmerged work")
    branch_name = wi.branch_name
    assert branch_name is not None
    head_before = _git_out(temp_git_repo, "rev-parse", "main")

    with pytest.raises(ConflictError) as exc:
        wt_svc.merge_and_cleanup_worktree(wi.id, actor=ActorType.HUMAN)

    msg = str(exc.value)
    assert f"Branch {branch_name} is not merged into main yet" in msg
    assert f"git merge --no-ff {branch_name}" in msg
    assert "click Confirm merged again" in msg
    # nothing changed
    assert wt_path.exists()
    assert _branch_exists(temp_git_repo, branch_name)
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW
    assert _git_out(temp_git_repo, "rev-parse", "main") == head_before
    assert not (temp_git_repo / "login.py").exists()
    assert _merge_subcommands(git_spy) == []


def test_confirm_merged_refused_when_worktree_dirty_and_never_commits(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    git_spy: list[list[str]],
) -> None:
    wi, wt_path, wi_svc, wt_svc = _review_item(db_conn, settings, "Dirty worktree")
    branch_name = wi.branch_name
    assert branch_name is not None
    _human_merge(temp_git_repo, branch_name)
    (wt_path / "auth_utils.py").write_text("def hash_token(): pass\n", encoding="utf-8")
    commits_before = _git_out(wt_path, "rev-list", "--count", "HEAD")

    with pytest.raises(ConflictError, match="uncommitted changes"):
        wt_svc.merge_and_cleanup_worktree(wi.id, actor=ActorType.HUMAN)

    assert (wt_path / "auth_utils.py").exists()  # the work is protected
    assert _branch_exists(temp_git_repo, branch_name)
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW
    assert _git_out(wt_path, "rev-list", "--count", "HEAD") == commits_before  # no auto-commit
    assert not any(c[:1] in (["add"], ["commit"]) or "commit" in c for c in git_spy)


def test_confirm_merged_requires_human_and_review_status(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    wi, _wt_path, wi_svc, wt_svc = _review_item(db_conn, settings, "Guards", to_review=False)
    with pytest.raises(SecurityViolationError, match="Only a human actor"):
        wt_svc.merge_and_cleanup_worktree(wi.id, actor=ActorType.AGENT)
    # Not in READY_FOR_REVIEW: refused, no implicit status walking
    with pytest.raises(ConflictError, match="READY_FOR_REVIEW"):
        wt_svc.merge_and_cleanup_worktree(wi.id, actor=ActorType.HUMAN)
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.BACKLOG


def test_confirm_merged_cleanup_failure_still_marks_done_with_warning(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.worktrees as wt_mod

    wi, wt_path, wi_svc, wt_svc = _review_item(db_conn, settings, "Cleanup fails")
    assert wi.branch_name is not None
    _human_merge(temp_git_repo, wi.branch_name)
    real = wt_mod.run_git

    def flaky(repo_path, args, **kwargs):
        if list(args)[:2] == ["worktree", "remove"]:
            return subprocess.CompletedProcess(args, 1, "", "simulated failure")
        return real(repo_path, args, **kwargs)

    monkeypatch.setattr(wt_mod, "run_git", flaky)
    result = wt_svc.merge_and_cleanup_worktree(wi.id, actor=ActorType.HUMAN)

    assert result["status"] == "DONE"
    assert result["worktree_removed"] is False
    assert any("worktree not removed" in w for w in result["warnings"])
    assert wt_path.exists()  # we did not force anything
    assert _branch_exists(temp_git_repo, wi.branch_name)  # branch kept while worktree remains
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.DONE


def _client(settings: Settings) -> TestClient:
    client = TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")
    assert client.get("/").status_code == 200
    return client


def test_merge_route_refuses_unmerged_with_toast_and_409(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    git_spy: list[list[str]],
) -> None:
    wi, wt_path, wi_svc, _wt_svc = _review_item(db_conn, settings, "Route refusal")
    client = _client(settings)
    origin = {"Origin": f"http://127.0.0.1:{settings.port}"}
    back = f"/?view=workstation&wi={wi.id}"

    # Browser form post: redirected back to the card with an error toast
    res = client.post(
        f"/work-items/{wi.id}/merge",
        headers=origin,
        data={"actor": "human", "return_to": back, "toast": f"#{wi.id} -> Done"},
        follow_redirects=False,
    )
    assert res.status_code == 303
    loc = res.headers["location"]
    assert loc.startswith(back + "&toast=")
    assert "tk=error" in loc
    from urllib.parse import parse_qs, urlparse

    toast = parse_qs(urlparse(loc).query)["toast"][0]
    assert f"Branch {wi.branch_name} is not merged into main yet" in toast
    assert f"git merge --no-ff {wi.branch_name}" in toast
    assert wt_path.exists() and _branch_exists(temp_git_repo, wi.branch_name or "")
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW

    # JSON caller: 409 with the same message
    res = client.post(
        f"/work-items/{wi.id}/merge",
        headers={**origin, "Accept": "application/json"},
        json={"actor": "human"},
    )
    assert res.status_code == 409
    assert "not merged into main yet" in res.json()["detail"]
    assert _merge_subcommands(git_spy) == []


def test_merge_route_confirms_after_human_merge_and_is_idempotent(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    git_spy: list[list[str]],
) -> None:
    wi, wt_path, wi_svc, _wt_svc = _review_item(db_conn, settings, "Route confirm")
    assert wi.branch_name is not None
    _human_merge(temp_git_repo, wi.branch_name)
    client = _client(settings)
    origin = {"Origin": f"http://127.0.0.1:{settings.port}"}
    back = f"/?view=workstation&wi={wi.id}"

    res = client.post(
        f"/work-items/{wi.id}/merge",
        headers=origin,
        data={"actor": "human", "return_to": back, "toast": f"#{wi.id} -> Done"},
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert res.headers["location"].startswith(back + "&toast=")
    assert "tk=error" not in res.headers["location"]
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.DONE
    assert not wt_path.exists()
    assert not _branch_exists(temp_git_repo, wi.branch_name)

    # Second submission: idempotent, no error
    again = client.post(
        f"/work-items/{wi.id}/merge",
        headers=origin,
        data={"actor": "human", "return_to": back},
        follow_redirects=False,
    )
    assert again.status_code == 303
    again_json = client.post(
        f"/work-items/{wi.id}/merge",
        headers={**origin, "Accept": "application/json"},
        json={"actor": "human"},
    )
    assert again_json.status_code == 200 and again_json.json()["already_merged"] is True
    # No `git merge` argv was ever executed by the route
    assert _merge_subcommands(git_spy) == []


def test_merge_route_rejects_non_human_actor(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    wi, _wt_path, wi_svc, _wt_svc = _review_item(db_conn, settings, "Agent confirm")
    assert wi.branch_name is not None
    _human_merge(temp_git_repo, wi.branch_name)
    client = _client(settings)
    res = client.post(
        f"/work-items/{wi.id}/merge",
        headers={"Origin": f"http://127.0.0.1:{settings.port}", "Accept": "application/json"},
        json={"actor": "agent"},
    )
    assert res.status_code == 403
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW


def test_api_review_diff_and_merge_routes(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    wi, _wt_path, wi_svc, _wt_svc = _review_item(
        db_conn, settings, "Web API feature", commit_file="api_test.py", to_review=False
    )
    client = _client(settings)

    res_json = client.get(
        f"/work-items/{wi.id}/review-diff", headers={"Accept": "application/json"}
    )
    assert res_json.status_code == 200
    data = res_json.json()
    assert data["ahead_commits"] == 1
    assert data["can_merge"] is True

    res_html = client.get(
        f"/work-items/{wi.id}/review-diff",
        headers={"HX-Request": "true", "Accept": "text/html"},
    )
    assert res_html.status_code == 200
    assert "pr-review-container" in res_html.text
    # The old auto-merge button is gone; merge actions/hints live only in the card's next-action row.
    assert "Merge into Main &amp; Cleanup" not in res_html.text
    assert "git merge --no-ff" not in res_html.text and "merge-into-main" not in res_html.text

    # Not in review yet: confirm is refused (409), item unchanged
    refused = client.post(
        f"/work-items/{wi.id}/merge",
        headers={
            "HX-Request": "true",
            "Origin": f"http://127.0.0.1:{settings.port}",
        },
        data={"actor": "human"},
    )
    assert refused.status_code == 409
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.BACKLOG


def test_cockpit_card_renders_diff_panel_and_forms_return_to_card(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    wi, _wt_path, _wi_svc, _wt_svc = _review_item(
        db_conn, settings, "Panel in cockpit", commit_file="solver.py"
    )
    client = _client(settings)
    page = client.get("/").text
    assert f'id="work-item-diff-{wi.id}"' in page
    assert "pr-review-container" in page
    assert "interactive-diff-view" in page  # line-comment capable diff
    assert "btn-diff-add-comment" in page
    back = f"/?view=workstation&amp;wi={wi.id}"
    assert f'name="return_to" value="{back}"' in page
    # Confirm button copy and merge hint
    assert "Confirm merged" in page
    assert f"git merge --no-ff {wi.branch_name}" in page
    assert "Merge into Main" not in page


def test_panel_comment_and_resolve_forms_redirect_back_to_card(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    from urllib.parse import parse_qs, urlparse

    from app.services.pr_comments import PRCommentService

    wi, _wt_path, _wi_svc, _wt_svc = _review_item(
        db_conn, settings, "Comment flow", commit_file="solver.py"
    )
    client = _client(settings)
    origin = {"Origin": f"http://127.0.0.1:{settings.port}"}
    back = f"/?view=workstation&wi={wi.id}"

    add = client.post(
        f"/work-items/{wi.id}/comments",
        headers=origin,
        data={
            "file_path": "solver.py",
            "line_number": "1",
            "diff_side": "new",
            "comment_text": "Please rename this",
            "return_to": back,
            "toast": f"#{wi.id}: comment saved",
        },
        follow_redirects=False,
    )
    assert add.status_code == 303
    assert add.headers["location"].startswith(back + "&toast=")
    assert parse_qs(urlparse(add.headers["location"]).query)["toast"] == [f"#{wi.id}: comment saved"]
    comments = PRCommentService(db_conn).list_comments(wi.id)
    assert len(comments) == 1 and comments[0].comment_text == "Please rename this"

    # The comment now shows in the rendered card with a Resolve form returning to the card
    page = client.get("/").text
    assert "Please rename this" in page
    assert f"/work-items/{wi.id}/comments/{comments[0].id}/resolve" in page

    resolve = client.post(
        f"/work-items/{wi.id}/comments/{comments[0].id}/resolve",
        headers=origin,
        data={"return_to": back, "toast": f"#{wi.id}: comment resolved"},
        follow_redirects=False,
    )
    assert resolve.status_code == 303
    assert resolve.headers["location"].startswith(back + "&toast=")
    assert PRCommentService(db_conn).get_comment(comments[0].id).resolved

    # Off-site return_to is ignored (falls back to JSON for non-redirect callers)
    evil = client.post(
        f"/work-items/{wi.id}/comments",
        headers=origin,
        data={
            "file_path": "solver.py",
            "line_number": "1",
            "comment_text": "x",
            "return_to": "//evil.example/",
        },
        follow_redirects=False,
    )
    assert evil.status_code == 201
