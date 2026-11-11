"""Project onboarding: repo auto-init, warnings, vault folder, scan CTA, test_command."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.main import create_app
from app.services import SecurityViolationError, ValidationError, git_info
from app.services.projects import ProjectService

JSON = {"Accept": "application/json"}


def _client(settings: Settings) -> TestClient:
    client = TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")
    client.get("/")  # obtain the local session cookie required for POSTs
    return client


def _post(client: TestClient, url: str, data: dict[str, str]):
    return client.post(
        url,
        data=data,
        headers={"Origin": f"http://127.0.0.1:{client.base_url.port}"},
        follow_redirects=False,
    )


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args], cwd=str(repo), shell=False, capture_output=True, text=True, check=False
    )
    assert res.returncode == 0, res.stderr
    return res.stdout.strip()


def _commit_count(repo: Path) -> int:
    return int(_git(repo, "rev-list", "--count", "HEAD"))


def _toast(resp) -> str:
    return parse_qs(urlparse(resp.headers["location"]).query).get("toast", [""])[0]


def test_register_nonexistent_path_creates_repo_with_one_commit(db_conn, settings) -> None:
    ProjectService(db_conn, settings).register_project(
        name="Fresh", repo_path="$CODE_ROOT/fresh", auto_init=True, default_branch="main"
    )
    repo = settings.code_root / "fresh"
    assert (repo / ".git").is_dir()
    assert (repo / "README.md").is_file()
    assert _commit_count(repo) == 1
    assert _git(repo, "symbolic-ref", "--short", "HEAD") == "main"


def test_existing_non_git_folder_is_initialized(db_conn, settings) -> None:
    folder = settings.code_root / "legacy"
    folder.mkdir()
    (folder / "app.py").write_text("print('hi')\n", encoding="utf-8")
    svc = ProjectService(db_conn, settings)
    svc.register_project(name="Legacy", repo_path="$CODE_ROOT/legacy", auto_init=True)
    assert (folder / ".git").is_dir()
    assert _commit_count(folder) == 1
    tracked = _git(folder, "ls-files")
    assert "app.py" in tracked and "README.md" in tracked
    assert svc.last_warnings == []


def test_existing_readme_is_not_overwritten(db_conn, settings) -> None:
    folder = settings.code_root / "readme-keep"
    folder.mkdir()
    (folder / "README.md").write_text("mine\n", encoding="utf-8")
    ProjectService(db_conn, settings).register_project(
        name="Keep", repo_path="$CODE_ROOT/readme-keep", auto_init=True
    )
    assert (folder / "README.md").read_text(encoding="utf-8") == "mine\n"


def test_existing_git_repo_with_history_untouched(db_conn, settings, temp_git_repo) -> None:
    before = _git(temp_git_repo, "rev-parse", "HEAD")
    (temp_git_repo / "dirty.txt").write_text("wip", encoding="utf-8")
    ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", auto_init=True
    )
    assert _git(temp_git_repo, "rev-parse", "HEAD") == before
    assert _commit_count(temp_git_repo) == 1
    assert "?? dirty.txt" in _git(temp_git_repo, "status", "--porcelain")


def test_existing_repo_without_commits_gets_initial_commit(db_conn, settings) -> None:
    folder = settings.code_root / "empty-repo"
    folder.mkdir()
    _git(folder, "init", "-b", "main")
    ProjectService(db_conn, settings).register_project(
        name="EmptyRepo", repo_path="$CODE_ROOT/empty-repo", auto_init=True
    )
    assert _commit_count(folder) == 1


def test_commit_succeeds_without_git_identity(db_conn, settings, monkeypatch, tmp_path) -> None:
    # Isolate from the machine's global git identity.
    empty_cfg = tmp_path / "gitconfig"
    empty_cfg.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_cfg))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(empty_cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "EMAIL",
    ):
        monkeypatch.delenv(var, raising=False)
    svc = ProjectService(db_conn, settings)
    svc.register_project(name="NoIdent", repo_path="$CODE_ROOT/noident", auto_init=True)
    repo = settings.code_root / "noident"
    assert _commit_count(repo) == 1
    assert svc.last_warnings == []
    assert _git(repo, "log", "-1", "--format=%an") == "Tessella"
    # identity was passed per-command only, never persisted
    res = subprocess.run(
        ["git", "config", "--local", "user.name"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        shell=False,
    )
    assert res.stdout.strip() == ""


def test_commit_failure_warning_surfaces_in_redirect_toast(settings, monkeypatch) -> None:
    real = git_info.run_git

    def failing(repo, args, **kw):
        if "commit" in list(args):
            return subprocess.CompletedProcess(args, 1, "", "fatal: simulated commit failure")
        return real(repo, args, **kw)

    monkeypatch.setattr(git_info, "run_git", failing)
    client = _client(settings)
    resp = _post(
        client,
        "/projects",
        {"name": "Warny", "repo_path": "$CODE_ROOT/warny", "preferred_adapter": "noop"},
    )
    assert resp.status_code == 303
    toast = _toast(resp)
    assert "Registered Warny" in toast
    assert "warning: initial commit failed: fatal: simulated commit failure" in toast
    # registration itself still succeeded
    assert any(p["name"] == "Warny" for p in client.get("/projects", headers=JSON).json())


def test_git_missing_is_reported_as_warning(db_conn, settings, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(git_info, "run_git", boom)
    svc = ProjectService(db_conn, settings)
    svc.register_project(name="NoGit", repo_path="$CODE_ROOT/nogit", auto_init=True)
    assert any("git is not installed" in w for w in svc.last_warnings)


def test_clean_registration_toast_has_no_warning(settings) -> None:
    resp = _post(_client(settings), "/projects", {"name": "Clean", "repo_path": "$CODE_ROOT/clean"})
    assert _toast(resp) == "Registered Clean"


def test_vault_folder_created_on_register(settings) -> None:
    _post(
        _client(settings),
        "/projects",
        {"name": "Vaulty", "repo_path": "$CODE_ROOT/vaulty", "obsidian_path": "Projects/Vaulty"},
    )
    assert (settings.vault_root / "Projects" / "Vaulty").is_dir()


def test_obsidian_path_escape_rejected_before_repo_created(db_conn, settings) -> None:
    with pytest.raises((SecurityViolationError, ValidationError)):
        ProjectService(db_conn, settings).register_project(
            name="Esc", repo_path="$CODE_ROOT/esc", obsidian_path="../../outside", auto_init=True
        )
    assert not (settings.code_root / "esc").exists()


def test_test_command_field_rendered_and_saved(settings) -> None:
    client = _client(settings)
    html = client.get("/").text
    assert 'name="test_command"' in html
    assert 'placeholder="uv run pytest"' in html
    _post(
        client,
        "/projects",
        {"name": "Tester", "repo_path": "$CODE_ROOT/tester", "test_command": "uv run pytest -q"},
    )
    projects = client.get("/projects", headers=JSON).json()
    assert [p["test_command"] for p in projects if p["name"] == "Tester"] == ["uv run pytest -q"]


def test_scan_button_is_primary_cta_when_vault_empty(settings) -> None:
    client = _client(settings)
    _post(client, "/projects", {"name": "Empty", "repo_path": "$CODE_ROOT/empty"})
    html = client.get("/").text
    assert 'id="memory-scan-btn-primary"' in html
    assert "Scan repo &rarr; propose notes" in html
    assert 'name="return_to" value="/?view=approvals"' in html


def test_scan_button_is_small_when_vault_has_notes(
    settings, temp_obsidian_vault, temp_git_repo
) -> None:
    client = _client(settings)
    _post(
        client,
        "/projects",
        {"name": "Alpha", "repo_path": "$CODE_ROOT/alpha-app", "obsidian_path": "Projects/Alpha"},
    )
    html = client.get("/").text
    assert 'id="memory-scan-btn"' in html
    assert 'id="memory-scan-btn-primary"' not in html


def test_scan_form_post_redirects_to_approvals_and_approval_writes_note(settings) -> None:
    client = _client(settings)
    _post(client, "/projects", {"name": "Scanme", "repo_path": "$CODE_ROOT/scanme"})
    pid = client.get("/projects", headers=JSON).json()[0]["id"]

    resp = _post(
        client,
        f"/projects/{pid}/scan",
        {"return_to": "/?view=approvals", "toast": "Repo scanned"},
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/?view=approvals&toast=")
    assert "Repo scanned" in _toast(resp)

    # an off-site return_to is ignored
    evil = _post(client, f"/projects/{pid}/scan", {"return_to": "//evil.example/x"})
    assert evil.headers["location"] == "/"

    approvals = client.get(f"/approvals?project_id={pid}", headers=JSON).json()
    notes = [a for a in approvals if a["proposal_type"] == "write_obsidian_note"]
    assert notes, approvals
    target = notes[0]
    rel = json.loads(target["payload_json"])["rel_path"]
    assert not (settings.vault_root / rel).exists()  # nothing written before approval
    ok = _post(client, f"/approvals/{target['id']}/approve", {})
    assert ok.status_code in (200, 303), ok.text
    assert (settings.vault_root / rel).is_file()


def test_project_switcher_focus_returns_to_dashboard(settings) -> None:
    client = _client(settings)
    _post(client, "/projects", {"name": "One", "repo_path": "$CODE_ROOT/one"})
    _post(client, "/projects", {"name": "Two", "repo_path": "$CODE_ROOT/two"})
    projects = client.get("/projects", headers=JSON).json()
    two = next(p for p in projects if p["name"] == "Two")
    assert f'action="/projects/{two["id"]}/focus"' in client.get("/").text
    resp = _post(client, f"/projects/{two['id']}/focus", {})
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"
    projects = client.get("/projects", headers=JSON).json()
    assert [p["name"] for p in projects if p["is_focused"]] == ["Two"]
