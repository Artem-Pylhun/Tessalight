"""Abandon (soft) and delete-permanently (hard) for work items; branch and vault are never touched."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse
import subprocess

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.main import create_app
from app.models import (
    ActorType,
    ExecutionMode,
    ProposalType,
    RunStatus,
    SessionKind,
    TraceEventType,
    WorkflowType,
    WorkItemStatus,
)
from app.repositories.notes import NoteRepository
from app.services import ConflictError, SecurityViolationError, git_info
from app.services.approvals import ApprovalService
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.sessions import SessionService
from app.services.tasks import TaskService
from app.services.work_item_lifecycle import WorkItemLifecycleService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService

LINKED_TABLES = (
    "trace_events", "spans", "handoff_packets", "tasks", "approvals", "notes", "notes_fts",
    "pr_review_comments", "work_item_events", "runs", "agent_sessions",
)


def _client(settings: Settings) -> TestClient:
    client = TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")
    client.get("/")  # obtain the local session cookie required for POSTs
    return client


def _post(client: TestClient, url: str, data: dict[str, str] | None = None, *, json_: bool = False):
    headers = {"Origin": f"http://127.0.0.1:{client.base_url.port}"}
    if json_:
        headers["Accept"] = "application/json"
    return client.post(url, data=data or {}, headers=headers, follow_redirects=False)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@local", *args],
        cwd=str(cwd), shell=False, capture_output=True, text=True, check=True,
    )
    return res.stdout


def _project(conn, settings):
    return ProjectService(conn, settings).register_project(
        name="Del", repo_path="$CODE_ROOT/alpha-app", preferred_adapter="noop", focus=True
    )


def _setup(conn, settings, temp_git_repo, *, title: str = "Add login"):
    project = _project(conn, settings)
    wi = WorkItemService(conn).create_work_item(project_id=project.id, title=title)
    wi = WorktreeService(conn, settings).ensure_worktree(wi.id)
    return project, wi


def _seed(conn, project, wi, *, active_run: bool = False, session: bool = False) -> dict[str, int]:
    """Create one row in every table linked to the work item."""
    run = RunService(conn).create_run(
        project_id=project.id, workflow_type=WorkflowType.CONTINUE, execution_mode=ExecutionMode.READ_ONLY,
        work_item_id=wi.id, working_directory=wi.worktree_path or "",
    )
    RunService(conn).record_trace(run.id, TraceEventType.GUARDRAIL, {"event": "seed"})
    if not active_run:
        conn.execute("UPDATE runs SET status = 'COMPLETED' WHERE id = ?", (run.id,))
    now = "2026-01-01T00:00:00Z"
    conn.execute(
        "INSERT INTO spans (trace_id, span_id, run_id, work_item_id, name, start_time_unix_nano, created_at)"
        " VALUES ('t', ?, ?, ?, 'n', 1, ?)", (f"s-{wi.id}", run.id, wi.id, now),
    )
    conn.execute(
        "INSERT INTO handoff_packets (project_id, work_item_id, run_id, from_role, to_role, from_adapter,"
        " to_adapter, summary, created_at) VALUES (?, ?, ?, 'a', 'b', 'noop', 'noop', 's', ?)",
        (project.id, wi.id, run.id, now),
    )
    conn.execute(
        "INSERT INTO pr_review_comments (work_item_id, file_path, line_number, comment_text, created_at, updated_at)"
        " VALUES (?, 'a.py', 1, 'c', ?, ?)", (wi.id, now, now),
    )
    TaskService(conn).create_task(project_id=project.id, work_item_id=wi.id, title="step")
    appr = ApprovalService(conn).propose(
        project_id=project.id, proposal_type=ProposalType.PROPOSE_PLAN,
        payload={"title": "Plan", "steps": ["one"]}, work_item_id=wi.id, run_id=run.id,
    )
    NoteRepository(conn).create(project_id=project.id, title="Note", content="body text", work_item_id=wi.id)
    sess_id = 0
    if session:
        sess = SessionService(conn, None).start_session(
            project_id=project.id, session_kind=SessionKind.CODING, work_item_id=wi.id,
            working_directory=wi.worktree_path or "",
        )
        sess_id = sess.id
    return {"run": run.id, "approval": appr.id, "session": sess_id}


def _count(conn, table: str, wi_id: int) -> int:
    if table == "trace_events":
        sql = "SELECT COUNT(*) FROM trace_events WHERE run_id IN (SELECT id FROM runs WHERE work_item_id = ?)"
    elif table == "notes_fts":
        sql = "SELECT COUNT(*) FROM notes_fts WHERE rowid IN (SELECT id FROM notes WHERE work_item_id = ?)"
    else:
        sql = f"SELECT COUNT(*) FROM {table} WHERE work_item_id = ?"
    return int(conn.execute(sql, (wi_id,)).fetchone()[0])


def _branches(repo: Path) -> list[str]:
    return [b.strip().lstrip("* ") for b in _git(repo, "branch", "--list").splitlines()]


# ----------------------------------------------------------------------------- abandon
def test_abandon_cancels_run_rejects_approvals_ends_session_removes_worktree_keeps_branch(
    db_conn, settings, temp_git_repo
) -> None:
    project, wi = _setup(db_conn, settings, temp_git_repo)
    ids = _seed(db_conn, project, wi, active_run=True, session=True)
    wt = Path(wi.worktree_path)
    assert wt.exists()

    updated = WorkItemLifecycleService(db_conn, settings).abandon(wi.id)

    assert updated.status == WorkItemStatus.ABANDONED
    assert db_conn.execute("SELECT status FROM runs WHERE id = ?", (ids["run"],)).fetchone()[0] == str(RunStatus.CANCELLED)
    ap = db_conn.execute("SELECT status, reviewer_note FROM approvals WHERE id = ?", (ids["approval"],)).fetchone()
    assert (ap["status"], ap["reviewer_note"]) == ("REJECTED", "[system] work item abandoned")
    assert db_conn.execute("SELECT status FROM agent_sessions WHERE id = ?", (ids["session"],)).fetchone()[0] == "ENDED"
    assert not wt.exists()
    assert wi.branch_name in _branches(temp_git_repo)
    after = WorkItemService(db_conn).get_work_item(wi.id)
    assert after.worktree_path is None and after.branch_name == wi.branch_name
    assert _count(db_conn, "tasks", wi.id) == 1  # history kept


def test_abandon_dirty_worktree_refused_without_discard_flag(db_conn, settings, temp_git_repo) -> None:
    project, wi = _setup(db_conn, settings, temp_git_repo)
    wt = Path(wi.worktree_path)
    (wt / "src.py").write_text("changed = 1\n", encoding="utf-8")
    ids = _seed(db_conn, project, wi, active_run=True)

    with pytest.raises(ConflictError, match="uncommitted"):
        WorkItemLifecycleService(db_conn, settings).abandon(wi.id)
    # refusal happened before any side effect
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.BACKLOG
    assert db_conn.execute("SELECT status FROM runs WHERE id = ?", (ids["run"],)).fetchone()[0] == "QUEUED"
    assert wt.exists()

    WorkItemLifecycleService(db_conn, settings).abandon(wi.id, discard_changes=True)
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.ABANDONED
    assert not wt.exists()
    assert wi.branch_name in _branches(temp_git_repo)


def test_abandon_non_human_refused(db_conn, settings, temp_git_repo) -> None:
    _, wi = _setup(db_conn, settings, temp_git_repo)
    with pytest.raises(SecurityViolationError):
        WorkItemLifecycleService(db_conn, settings).abandon(wi.id, actor=ActorType.AGENT)
    r = _post(_client(settings), f"/work-items/{wi.id}/abandon", {"actor": "agent"}, json_=True)
    assert r.status_code == 403
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.BACKLOG


def test_abandon_route_dirty_warn_toast_and_discard(db_conn, settings, temp_git_repo) -> None:
    _, wi = _setup(db_conn, settings, temp_git_repo)
    (Path(wi.worktree_path) / "src.py").write_text("changed = 1\n", encoding="utf-8")
    client = _client(settings)

    r = _post(client, f"/work-items/{wi.id}/abandon", {"return_to": f"/?view=workstation&wi={wi.id}"})
    assert r.status_code == 303 and "tk=warn" in r.headers["location"]
    assert _post(client, f"/work-items/{wi.id}/abandon", json_=True).status_code == 409

    r = _post(client, f"/work-items/{wi.id}/abandon", {"discard_changes": "1"})
    assert r.status_code == 303 and "tk=warn" not in r.headers["location"]
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.ABANDONED


def test_reopen_then_implement_recreates_worktree_on_existing_branch(db_conn, settings, temp_git_repo) -> None:
    _, wi = _setup(db_conn, settings, temp_git_repo)
    wt = Path(wi.worktree_path)
    (wt / "feature.txt").write_text("x\n", encoding="utf-8")
    _git(wt, "add", "feature.txt")
    _git(wt, "commit", "-m", "work")
    WorkItemLifecycleService(db_conn, settings).abandon(wi.id)
    assert not wt.exists()

    client = _client(settings)
    r = _post(client, f"/work-items/{wi.id}/transition", {"to_status": "READY", "actor": "human"}, json_=True)
    assert r.status_code == 200 and r.json()["status"] == "READY"

    again = WorktreeService(db_conn, settings).ensure_worktree(wi.id)
    assert Path(again.worktree_path).exists()
    assert (Path(again.worktree_path) / "feature.txt").exists()  # committed work survived on the branch
    assert again.branch_name == wi.branch_name


# ----------------------------------------------------------------------------- delete
def test_delete_refused_for_active_status_and_active_run(db_conn, settings, temp_git_repo) -> None:
    project, wi = _setup(db_conn, settings, temp_git_repo)
    WorkItemService(db_conn).transition_status(wi.id, WorkItemStatus.READY)
    WorkItemService(db_conn).transition_status(wi.id, WorkItemStatus.IN_PROGRESS)
    svc = WorkItemLifecycleService(db_conn, settings)
    with pytest.raises(ConflictError):
        svc.delete(wi.id)
    assert _post(_client(settings), f"/work-items/{wi.id}/delete", json_=True).status_code == 409

    _seed(db_conn, project, wi, active_run=True)
    db_conn.execute("UPDATE work_items SET status = 'ABANDONED' WHERE id = ?", (wi.id,))
    with pytest.raises(ConflictError, match="active run"):
        svc.delete(wi.id)
    assert WorkItemService(db_conn).get_work_item(wi.id) is not None


@pytest.mark.parametrize("status", ["ABANDONED", "DONE"])
def test_delete_removes_every_linked_row_keeps_other_items_branch_and_vault(
    db_conn, settings, temp_git_repo, temp_obsidian_vault, status
) -> None:
    project, wi = _setup(db_conn, settings, temp_git_repo)
    other = WorkItemService(db_conn).create_work_item(project_id=project.id, title="Other item")
    other = WorktreeService(db_conn, settings).ensure_worktree(other.id)
    _seed(db_conn, project, wi, session=True)
    _seed(db_conn, project, other, session=True)
    db_conn.execute("UPDATE agent_sessions SET status = 'ENDED'")
    db_conn.execute("UPDATE work_items SET status = ? WHERE id = ?", (status, wi.id))
    vault_before = {p: p.read_bytes() for p in temp_obsidian_vault.rglob("*") if p.is_file()}
    for t in LINKED_TABLES:
        assert _count(db_conn, t, wi.id) >= 1, t

    result = WorkItemLifecycleService(db_conn, settings).delete(wi.id)

    assert db_conn.execute("SELECT COUNT(*) FROM work_items WHERE id = ?", (wi.id,)).fetchone()[0] == 0
    for t in LINKED_TABLES:
        assert _count(db_conn, t, wi.id) == 0, t
        assert _count(db_conn, t, other.id) >= 1, f"other item rows must remain in {t}"
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):  # trigger protection is back in place
        db_conn.execute("DELETE FROM work_item_events WHERE work_item_id = ?", (other.id,))
    assert db_conn.execute("SELECT COUNT(*) FROM trace_events").fetchone()[0] == 1
    assert db_conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 1
    assert not Path(wi.worktree_path).exists()
    assert wi.branch_name in _branches(temp_git_repo)
    assert result["branch_kept"] is True
    assert result["message"].startswith(f"Deleted work item #{wi.id}. Branch {wi.branch_name} was kept")
    assert f"branch -D {wi.branch_name}" in result["message"] and str(temp_git_repo) in result["message"]
    assert {p: p.read_bytes() for p in temp_obsidian_vault.rglob("*") if p.is_file()} == vault_before


def test_delete_route_toast_json_and_dirty_worktree(db_conn, settings, temp_git_repo) -> None:
    _, wi = _setup(db_conn, settings, temp_git_repo)
    db_conn.execute("UPDATE work_items SET status = 'DONE' WHERE id = ?", (wi.id,))
    (Path(wi.worktree_path) / "src.py").write_text("changed = 1\n", encoding="utf-8")
    client = _client(settings)

    r = _post(client, f"/work-items/{wi.id}/delete")
    assert r.status_code == 303 and "tk=warn" in r.headers["location"]  # dirty: refused
    assert db_conn.execute("SELECT COUNT(*) FROM work_items WHERE id = ?", (wi.id,)).fetchone()[0] == 1

    r = _post(client, f"/work-items/{wi.id}/delete", {"discard_changes": "1"})
    assert r.status_code == 303
    loc = urlparse(r.headers["location"])
    assert "view=workstation" in loc.query
    toast = parse_qs(loc.query)["toast"][0]
    assert f"git -C {temp_git_repo} branch -D {wi.branch_name}" in toast
    assert _post(client, f"/work-items/{wi.id}/delete", json_=True).status_code == 404


def test_delete_json_success_and_non_human(db_conn, settings, temp_git_repo) -> None:
    _, wi = _setup(db_conn, settings, temp_git_repo)
    db_conn.execute("UPDATE work_items SET status = 'ABANDONED' WHERE id = ?", (wi.id,))
    client = _client(settings)
    assert _post(client, f"/work-items/{wi.id}/delete", {"actor": "agent"}, json_=True).status_code == 403
    r = _post(client, f"/work-items/{wi.id}/delete", json_=True)
    assert r.status_code == 200 and r.json()["deleted"] is True


def test_lifecycle_never_runs_forbidden_git(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    project, wi = _setup(db_conn, settings, temp_git_repo)
    _seed(db_conn, project, wi, active_run=True, session=True)
    argvs: list[list[str]] = []
    real_run = subprocess.run

    def spy(cmd, *a, **kw):
        argvs.append(list(cmd))
        assert kw.get("shell", False) is False
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(git_info.subprocess, "run", spy)
    svc = WorkItemLifecycleService(db_conn, settings)
    svc.abandon(wi.id)
    svc.delete(wi.id)

    assert any(a[:3] == ["git", "worktree", "remove"] for a in argvs)
    for a in argvs:
        sub = a[1:]
        assert "--force" not in sub and "-f" not in sub
        assert sub[0] not in {"merge", "rebase", "push", "clean", "reset"}
        assert not (sub[0] == "branch" and any(t.startswith(("-d", "-D", "--delete")) for t in sub[1:]))


# ----------------------------------------------------------------------------- UI
def _card(html: str, wi_id: int) -> str:
    start = html.index(f'id="wi-card-{wi_id}"')
    return html[start : html.index("</article>", start)]


def test_ui_danger_zone_buttons_and_confirm_attributes(db_conn, settings, temp_git_repo) -> None:
    project, active = _setup(db_conn, settings, temp_git_repo)
    gone = WorkItemService(db_conn).create_work_item(project_id=project.id, title="Gone")
    done = WorkItemService(db_conn).create_work_item(project_id=project.id, title="Finished")
    db_conn.execute("UPDATE work_items SET status = 'ABANDONED' WHERE id = ?", (gone.id,))
    db_conn.execute("UPDATE work_items SET status = 'DONE' WHERE id = ?", (done.id,))
    html = _client(settings).get("/").text

    a = _card(html, active.id)
    assert f'action="/work-items/{active.id}/abandon"' in a and 'data-confirm-click="Click again to abandon"' in a
    assert "Delete permanently" not in a and "Discard uncommitted changes" not in a

    marker = 'class="workstation-filter-panel" data-filter="Abandoned"'
    all_start = html.index('class="workstation-filter-panel" data-filter="All"')
    all_panel = html[all_start : html.index(marker)]
    abandoned_panel = html[html.index(marker) :]
    assert f'id="wi-card-{gone.id}"' in abandoned_panel
    assert f'id="wi-card-{gone.id}"' not in all_panel
    assert f'id="wi-card-{done.id}"' in all_panel
    assert "Abandoned <span>1</span>" in html

    g = _card(html, gone.id)
    assert 'data-action="reopen"' in g and 'value="READY"' in g
    assert f'action="/work-items/{gone.id}/delete"' in g
    assert 'data-confirm-click="Click again to delete forever"' in g
    assert "Git branch and your Obsidian notes are kept" in g
    d = _card(html, done.id)
    assert 'data-action="reopen"' not in d and f'action="/work-items/{done.id}/delete"' in d


def test_ui_discard_checkbox_only_when_dirty(db_conn, settings, temp_git_repo) -> None:
    _, wi = _setup(db_conn, settings, temp_git_repo)
    WorkItemService(db_conn).transition_status(wi.id, WorkItemStatus.READY)
    WorkItemService(db_conn).transition_status(wi.id, WorkItemStatus.IN_PROGRESS)
    client = _client(settings)
    assert 'name="discard_changes"' not in _card(client.get("/").text, wi.id)
    (Path(wi.worktree_path) / "src.py").write_text("changed = 1\n", encoding="utf-8")
    assert 'name="discard_changes"' in _card(client.get("/").text, wi.id)


def test_expanded_card_keeps_one_line_status_summary_visible() -> None:
    # The always-visible status line (steps + tests) is no longer hidden when the card opens; the step list
    # lives in a collapsible section whose own header duplicate is hidden instead.
    css = (Path(__file__).resolve().parents[1] / "app/ui/static/cockpit.css").read_text(encoding="utf-8")
    assert ".wf-card.open .wf-progress-line { display: none; }" not in css
    assert ".wf-sec-body .wf-steps-head { display: none; }" in css


def test_already_merged_tag_only_for_branch_with_own_commits(db_conn, settings, temp_git_repo) -> None:
    _, wi = _setup(db_conn, settings, temp_git_repo)
    WorkItemService(db_conn).transition_status(wi.id, WorkItemStatus.READY)
    WorkItemService(db_conn).transition_status(wi.id, WorkItemStatus.IN_PROGRESS)
    svc = WorktreeService(db_conn, settings)
    review = svc.inspect_worktree_review(wi.id)
    assert review.ahead_commits == 0 and review.has_own_commits is False
    assert "Already merged" not in _client(settings).get("/").text

    wt = Path(wi.worktree_path)
    (wt / "f.txt").write_text("x\n", encoding="utf-8")
    _git(wt, "add", "f.txt")
    _git(wt, "commit", "-m", "work")
    _git(temp_git_repo, "merge", "--no-ff", "-m", "human merge", wi.branch_name)
    review = svc.inspect_worktree_review(wi.id)
    assert review.is_merged_into_default and review.has_own_commits
    assert "Already merged" in _client(settings).get("/").text


def test_agent_review_refused_and_button_disabled_when_nothing_changed(db_conn, settings, temp_git_repo) -> None:
    _, wi = _setup(db_conn, settings, temp_git_repo)
    client = _client(settings)
    html = client.get("/").text
    assert 'data-action="agent-review" disabled' in _card(html, wi.id)
    assert _post(client, f"/work-items/{wi.id}/agent-review", json_=True).status_code == 409
    r = _post(client, f"/work-items/{wi.id}/agent-review")
    assert r.status_code == 303 and "tk=warn" in r.headers["location"]
    assert db_conn.execute("SELECT COUNT(*) FROM runs WHERE work_item_id = ?", (wi.id,)).fetchone()[0] == 0

    (Path(wi.worktree_path) / "src.py").write_text("changed = 1\n", encoding="utf-8")
    assert "disabled" not in _card(client.get("/").text, wi.id).split('data-action="agent-review"')[1].split(">")[0]
    assert _post(client, f"/work-items/{wi.id}/agent-review", json_=True).status_code == 202
