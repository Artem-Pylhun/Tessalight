"""Tests for live vault search and eval harness routes."""

from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import NoteType
from app.repositories.notes import NoteRepository
from app.services.projects import ProjectService


def _client(settings: Settings) -> TestClient:
    app = create_app(settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")
    client.get("/")
    return client


def _project(db_conn: sqlite3.Connection, settings: Settings, name: str = "Alpha") -> int:
    return ProjectService(db_conn, settings).register_project(
        name=name, repo_path="$CODE_ROOT/alpha-app"
    ).id


def _note(db_conn: sqlite3.Connection, pid: int, title: str, content: str, rel: str) -> None:
    NoteRepository(db_conn).create(
        project_id=pid, title=title, note_type=NoteType.GENERAL, content=content, obsidian_rel_path=rel
    )
    db_conn.commit()


def test_search_returns_hits_and_empty_states(db_conn, settings, temp_git_repo) -> None:
    pid = _project(db_conn, settings)
    _note(db_conn, pid, "Caching decision", "We chose sqlite caching strategy", "Projects/alpha/Caching.md")
    client = _client(settings)
    resp = client.get(f"/projects/{pid}/notes/search", params={"q": "caching"})
    assert resp.status_code == 200
    assert "Caching decision" in resp.text
    assert "Projects/alpha/Caching.md" in resp.text
    assert "Type to search" in client.get(f"/projects/{pid}/notes/search", params={"q": "   "}).text
    assert "No vault notes match" in client.get(f"/projects/{pid}/notes/search", params={"q": "zzzqqq"}).text


def test_search_fts_special_chars_do_not_raise(db_conn, settings, temp_git_repo) -> None:
    pid = _project(db_conn, settings)
    _note(db_conn, pid, "Alpha note", "alpha beta", "Projects/alpha/A.md")
    client = _client(settings)
    for q in ['"', "*", "-", "a:b", "(alpha", "alpha NEAR beta", 'alpha" OR "x', "AND OR NOT", "^alpha*"]:
        resp = client.get(f"/projects/{pid}/notes/search", params={"q": q})
        assert resp.status_code == 200, q


def test_search_unknown_project_404(db_conn, settings) -> None:
    assert _client(settings).get("/projects/9999/notes/search", params={"q": "x"}).status_code == 404


def test_search_never_returns_path_escape_notes(db_conn, settings, temp_git_repo) -> None:
    pid = _project(db_conn, settings)
    for i, rel in enumerate(["../../etc/secret.md", "C:/Windows/x.md", ".obsidian/cfg.md", "Projects/.git/x.md", "Projects/a.txt", ""]):
        _note(db_conn, pid, f"Leak{i}", "leakword content", rel)
    _note(db_conn, pid, "Safe", "leakword safe", "Projects/safe.md")
    text = _client(settings).get(f"/projects/{pid}/notes/search", params={"q": "leakword"}).text
    assert "Safe" in text
    for i in range(6):
        assert f"Leak{i}" not in text


def test_eval_get_empty_and_rows(db_conn, settings, temp_git_repo) -> None:
    pid = _project(db_conn, settings)
    client = _client(settings)
    resp = client.get(f"/projects/{pid}/evals")
    assert resp.status_code == 200
    assert "No eval results yet" in resp.text
    assert "Run suite" in resp.text
    db_conn.execute(
        "INSERT INTO eval_runs (suite_name, case_name, adapter_name, passed, plan_valid, scope_adherent, tool_correct, created_at) "
        "VALUES ('builtin','row_case','noop',1,1,1,1,'2026-01-01T00:00:00Z')"
    )
    db_conn.commit()
    assert "row_case" in client.get(f"/projects/{pid}/evals").text
    assert client.get("/projects/9999/evals").status_code == 404


def test_eval_post_enqueues_without_executing(db_conn, settings, temp_git_repo) -> None:
    pid = _project(db_conn, settings)
    client = _client(settings)
    resp = client.post(
        f"/projects/{pid}/evals/run", headers={"Origin": f"http://127.0.0.1:{settings.port}"}
    )
    assert resp.status_code == 202
    assert len(resp.json()["enqueued"]) == 2
    rows = db_conn.execute("SELECT status FROM runs WHERE project_id = ?", (pid,)).fetchall()
    assert len(rows) == 2 and all(r["status"] == "QUEUED" for r in rows)
    assert db_conn.execute("SELECT COUNT(*) FROM eval_runs").fetchone()[0] == 0


def test_eval_post_bad_origin_rejected(db_conn, settings, temp_git_repo) -> None:
    pid = _project(db_conn, settings)
    client = _client(settings)
    assert client.post(f"/projects/{pid}/evals/run", headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post(f"/projects/{pid}/evals/run").status_code == 403
    assert db_conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_worker_scores_queued_eval_run(db_conn, settings, temp_git_repo) -> None:
    from app.agents.noop import NoopAgentAdapter
    from app.services.eval_harness import EvalHarnessService
    from app.services.runs import RunService
    from app.services.worker import RunWorker

    pid = _project(db_conn, settings)
    project = ProjectService(db_conn, settings).get_project(pid)
    run_ids = EvalHarnessService(db_conn, settings).enqueue_suite(project)
    worker = RunWorker(settings, adapter_factory=lambda n, r: NoopAgentAdapter())
    svc = RunService(db_conn, settings=settings)
    for rid in run_ids:
        worker._execute_run_task(rid, "noop")
    assert db_conn.execute("SELECT COUNT(*) FROM eval_runs WHERE suite_name='builtin'").fetchone()[0] == 2
    assert all(svc.get_run(r).status != "QUEUED" for r in run_ids)
