"""Human-clicked "Merge into main", generated-file hygiene, per-file review actions, file-level comments."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import subprocess
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

import app.services.git_hygiene as hygiene
import app.services.worktrees as wt_mod
from app.config import Settings
from app.main import create_app
from app.models import ActorType, ExecutionMode, WorkflowType, WorkItemStatus
from app.services import ConflictError, SecurityViolationError, ValidationError
from app.services.context_packer import ContextPacker
from app.services.pr_comments import PRCommentService
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.text_tool_calls import TextToolCallApplier
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args], cwd=str(cwd), shell=False, capture_output=True, text=True, check=True
    )
    return res.stdout.strip()


def _commit(cwd: Path, msg: str) -> None:
    _git(cwd, "-c", "user.name=Tester", "-c", "user.email=t@local", "commit", "-m", msg)


def _branch_exists(repo: Path, branch: str) -> bool:
    return (
        subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=str(repo), shell=False
        ).returncode
        == 0
    )


def _item(db_conn, settings, title="Add login", *, commit_file: str | None = "login.py", to_review=True):
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", default_branch="main", focus=True
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, settings)
    wi = wt_svc.ensure_worktree(wi_svc.create_work_item(project_id=proj.id, title=title).id)
    wt = Path(wi.worktree_path)  # type: ignore[arg-type]
    if commit_file:
        (wt / commit_file).write_text("def login(): pass\n", encoding="utf-8")
        _git(wt, "add", commit_file)
        _commit(wt, "Add file")
    if to_review:
        for st in (WorkItemStatus.READY, WorkItemStatus.IN_PROGRESS, WorkItemStatus.READY_FOR_REVIEW):
            wi_svc.transition_status(wi.id, st, actor=ActorType.HUMAN)
    return proj, wi, wt, wi_svc, wt_svc


@pytest.fixture
def git_spy(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []
    real = wt_mod.run_git

    def spy(repo_path, args, **kwargs):
        calls.append([str(a) for a in args])
        return real(repo_path, args, **kwargs)

    monkeypatch.setattr(wt_mod, "run_git", spy)
    return calls


@pytest.fixture(autouse=True)
def _clear_test_cache():
    wt_mod._WORKTREE_TEST_CACHE.clear()
    yield
    wt_mod._WORKTREE_TEST_CACHE.clear()


def _client(settings: Settings) -> TestClient:
    client = TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")
    assert client.get("/").status_code == 200
    return client


# ------------------------------------------------------------------ Merge into main


def test_merge_into_main_success(db_conn, settings, temp_git_repo, git_spy) -> None:
    _p, wi, wt, wi_svc, wt_svc = _item(db_conn, settings)
    branch = wi.branch_name
    assert branch
    before = _git(temp_git_repo, "rev-parse", "main")

    result = wt_svc.merge_into_default(wi.id, actor=ActorType.HUMAN)

    assert result["merged"] is True and result["status"] == "DONE"
    parents = _git(temp_git_repo, "rev-list", "--parents", "-n", "1", "main").split()
    assert len(parents) == 3 and parents[1] == before  # --no-ff merge commit
    assert _git(temp_git_repo, "log", "-1", "--format=%s", "main") == f"Merge {branch}: Add login"
    assert (temp_git_repo / "login.py").exists()
    assert _git(temp_git_repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert not wt.exists()
    assert not _branch_exists(temp_git_repo, branch)
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.DONE
    merges = [c for c in git_spy if "merge" in c]
    assert len(merges) == 1 and "--no-ff" in merges[0] and "--no-edit" in merges[0]
    flat = [t for c in git_spy for t in c]
    assert "rebase" not in flat and "push" not in flat and "reset" not in flat
    assert "--force" not in flat and "-D" not in flat and "-a" not in flat


def _dirty_main(repo: Path, _wt: Path) -> None:
    (repo / "scratch.txt").write_text("wip\n", encoding="utf-8")


def _main_elsewhere(repo: Path, _wt: Path) -> None:
    _git(repo, "checkout", "-b", "other")


def _dirty_worktree(_repo: Path, wt: Path) -> None:
    (wt / "login.py").write_text("changed\n", encoding="utf-8")


def _conflict(repo: Path, wt: Path) -> None:
    (repo / "login.py").write_text("print('main version')\n", encoding="utf-8")
    _git(repo, "add", "login.py")
    _commit(repo, "main adds login.py")


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (_dirty_main, "primary checkout \(main\) has uncommitted changes"),
        (_main_elsewhere, "primary checkout is on 'other'"),
        (_dirty_worktree, "worktree has uncommitted changes"),
        (_conflict, "would conflict"),
    ],
)
def test_preflight_refusals_change_nothing(db_conn, settings, temp_git_repo, mutate, needle) -> None:
    _p, wi, wt, wi_svc, wt_svc = _item(db_conn, settings)
    mutate(temp_git_repo, wt)
    head_main = _git(temp_git_repo, "rev-parse", "HEAD")
    tip = _git(temp_git_repo, "rev-parse", wi.branch_name)  # type: ignore[arg-type]
    cur_branch = _git(temp_git_repo, "rev-parse", "--abbrev-ref", "HEAD")

    with pytest.raises(ConflictError, match=needle):
        wt_svc.merge_into_default(wi.id, actor=ActorType.HUMAN)

    assert _git(temp_git_repo, "rev-parse", "HEAD") == head_main
    assert _git(temp_git_repo, "rev-parse", "--abbrev-ref", "HEAD") == cur_branch
    assert _git(temp_git_repo, "rev-parse", wi.branch_name) == tip  # type: ignore[arg-type]
    assert wt.exists() and _branch_exists(temp_git_repo, wi.branch_name)  # type: ignore[arg-type]
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW


def test_refused_with_active_run(db_conn, settings, temp_git_repo) -> None:
    proj, wi, wt, wi_svc, wt_svc = _item(db_conn, settings)
    RunService(db_conn).create_run(
        project_id=proj.id, workflow_type=WorkflowType.CONTINUE, execution_mode=ExecutionMode.READ_ONLY,
        work_item_id=wi.id, working_directory=wi.worktree_path or "",
    )
    head = _git(temp_git_repo, "rev-parse", "HEAD")
    with pytest.raises(ConflictError, match="run"):
        wt_svc.merge_into_default(wi.id, actor=ActorType.HUMAN)
    assert _git(temp_git_repo, "rev-parse", "HEAD") == head and wt.exists()


def test_refused_with_zero_commits(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, _wi_svc, wt_svc = _item(db_conn, settings, commit_file=None)
    head = _git(temp_git_repo, "rev-parse", "HEAD")
    with pytest.raises(ConflictError, match="no commits ahead"):
        wt_svc.merge_into_default(wi.id, actor=ActorType.HUMAN)
    assert _git(temp_git_repo, "rev-parse", "HEAD") == head and wt.exists()


def _cache_tests(wt: Path, wi_id: int, **fields) -> None:
    head = _git(wt, "rev-parse", "HEAD")
    wt_mod._WORKTREE_TEST_CACHE[wi_id] = {"head_sha": head, **fields}


def test_refused_when_tests_fail(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, wi_svc, wt_svc = _item(db_conn, settings)
    _cache_tests(wt, wi.id, passed=False, status="failed", reason="2 failed")
    head = _git(temp_git_repo, "rev-parse", "HEAD")
    with pytest.raises(ConflictError, match="Tests are failing"):
        wt_svc.merge_into_default(wi.id, actor=ActorType.HUMAN)
    assert _git(temp_git_repo, "rev-parse", "HEAD") == head and wt.exists()
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW


def test_tests_setup_error_is_allowed_but_reported(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, _wi_svc, wt_svc = _item(db_conn, settings)
    _cache_tests(wt, wi.id, passed=False, status="setup_error", reason="pytest missing")
    result = wt_svc.merge_into_default(wi.id, actor=ActorType.HUMAN)
    assert result["status"] == "DONE"
    assert any("untested" in w for w in result["warnings"])


def test_stale_cached_result_triggers_fresh_run(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _p, wi, wt, _wi_svc, wt_svc = _item(db_conn, settings)
    wt_mod._WORKTREE_TEST_CACHE[wi.id] = {"head_sha": "stale", "passed": False, "status": "failed"}
    ran: list[int] = []

    def fake_run(self, work_item_id, **kw):
        ran.append(work_item_id)
        return {"passed": True, "status": "passed", "head_sha": ""}

    monkeypatch.setattr(WorktreeService, "run_worktree_tests", fake_run)
    assert wt_svc.merge_into_default(wi.id, actor=ActorType.HUMAN)["status"] == "DONE"
    assert ran == [wi.id]


def test_merge_failure_aborts_and_keeps_head(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _p, wi, wt, wi_svc, wt_svc = _item(db_conn, settings)
    real = wt_mod.run_git
    calls: list[list[str]] = []

    def flaky(repo_path, args, **kwargs):
        args = [str(a) for a in args]
        calls.append(args)
        if "merge" in args and "--no-ff" in args:
            return subprocess.CompletedProcess(["git"], 1, stdout="", stderr="boom: merge exploded")
        return real(repo_path, args, **kwargs)

    monkeypatch.setattr(wt_mod, "run_git", flaky)
    head = _git(temp_git_repo, "rev-parse", "HEAD")
    with pytest.raises(ConflictError, match="aborted.*boom"):
        wt_svc.merge_into_default(wi.id, actor=ActorType.HUMAN)
    assert ["merge", "--abort"] in calls
    assert _git(temp_git_repo, "rev-parse", "HEAD") == head
    assert wt.exists() and _branch_exists(temp_git_repo, wi.branch_name)  # type: ignore[arg-type]
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW


def test_non_human_actor_refused(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, _wi_svc, wt_svc = _item(db_conn, settings)
    head = _git(temp_git_repo, "rev-parse", "HEAD")
    with pytest.raises(SecurityViolationError):
        wt_svc.merge_into_default(wi.id, actor=ActorType.AGENT)
    assert _git(temp_git_repo, "rev-parse", "HEAD") == head and wt.exists()


def test_wrong_status_refused(db_conn, settings, temp_git_repo) -> None:
    _p, wi, _wt, _wi_svc, wt_svc = _item(db_conn, settings, to_review=False)
    with pytest.raises(ConflictError, match="READY_FOR_REVIEW"):
        wt_svc.merge_into_default(wi.id, actor=ActorType.HUMAN)


def test_merge_route_success_refusal_and_confirm_only_unchanged(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, wi_svc, _wt_svc = _item(db_conn, settings)
    client = _client(settings)
    origin = {"Origin": f"http://127.0.0.1:{settings.port}"}
    back = f"/?view=workstation&wi={wi.id}"

    # dirty main -> toast, nothing changes
    (temp_git_repo / "scratch.txt").write_text("x", encoding="utf-8")
    res = client.post(
        f"/work-items/{wi.id}/merge-into-main", headers=origin,
        data={"actor": "human", "return_to": back}, follow_redirects=False,
    )
    assert res.status_code == 303 and "tk=error" in res.headers["location"]
    assert "uncommitted" in parse_qs(urlparse(res.headers["location"]).query)["toast"][0]
    js = client.post(
        f"/work-items/{wi.id}/merge-into-main", headers={**origin, "Accept": "application/json"}, json={"actor": "human"}
    )
    assert js.status_code == 409 and "uncommitted" in js.json()["detail"]
    # agent actor -> 403
    bad = client.post(
        f"/work-items/{wi.id}/merge-into-main", headers={**origin, "Accept": "application/json"}, json={"actor": "agent"}
    )
    assert bad.status_code == 403
    # confirm-only route still refuses an unmerged branch
    conf = client.post(
        f"/work-items/{wi.id}/merge", headers={**origin, "Accept": "application/json"}, json={"actor": "human"}
    )
    assert conf.status_code == 409 and "not merged into main yet" in conf.json()["detail"]
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW

    (temp_git_repo / "scratch.txt").unlink()
    ok = client.post(
        f"/work-items/{wi.id}/merge-into-main", headers=origin,
        data={"actor": "human", "return_to": back}, follow_redirects=False,
    )
    assert ok.status_code == 303 and "tk=error" not in ok.headers["location"]
    toast = parse_qs(urlparse(ok.headers["location"]).query)["toast"][0]
    assert f"#{wi.id} merged into main and marked Done" in toast
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.DONE and not wt.exists()
    again = client.post(
        f"/work-items/{wi.id}/merge-into-main", headers={**origin, "Accept": "application/json"}, json={"actor": "human"}
    )
    assert again.status_code == 200 and again.json()["already_merged"] is True


def test_cards_offer_merge_into_main_primary(db_conn, settings, temp_git_repo) -> None:
    _p, wi, _wt, _wi_svc, _wt_svc = _item(db_conn, settings)
    page = _client(settings).get("/?view=workstation").text
    assert f"/work-items/{wi.id}/merge-into-main" in page
    assert "Merge manually instead" in page or "merge yourself" in page
    assert "Confirm merged" in page


# ------------------------------------------------------------------ Generated files


def test_step_commit_excludes_junk_but_keeps_tracked_dist(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, _s, _w = _item(db_conn, settings, commit_file=None, to_review=False)
    # a repo that already tracks dist/ on its own: dist is NOT junk there
    (wt / "dist").mkdir()
    (wt / "dist" / "keep.js").write_text("1\n", encoding="utf-8")
    _git(wt, "add", "dist/keep.js")
    _commit(wt, "track dist")
    (wt / "dist" / "keep.js").write_text("2\n", encoding="utf-8")
    for rel, data in {
        "__pycache__/todo.cpython-314.pyc": b"\x00",
        "tests/__pycache__/t.pyc": b"\x00",
        "mod.pyo": b"\x00",
        "node_modules/x/index.js": b"x",
        "build/out.txt": b"x",  # build/ not tracked -> still junk? tracked check is per name, none tracked here
        ".pytest_cache/v": b"x",
        "pkg.egg-info/PKG-INFO": b"x",
        "app.log": b"x",
        "real.py": b"print(1)\n",
    }.items():
        p = wt / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    hygiene.stage_changes_excluding_junk(wt)
    staged = set(_git(wt, "diff", "--cached", "--name-only").splitlines())
    assert staged == {"real.py", "dist/keep.js"}
    assert (wt / "__pycache__" / "todo.cpython-314.pyc").exists()  # working tree untouched


def test_untracked_dist_is_junk_when_not_tracked(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, _s, _w = _item(db_conn, settings, commit_file=None, to_review=False)
    (wt / "dist").mkdir()
    (wt / "dist" / "bundle.js").write_text("x", encoding="utf-8")
    (wt / "a.py").write_text("x = 1\n", encoding="utf-8")
    hygiene.stage_changes_excluding_junk(wt)
    assert set(_git(wt, "diff", "--cached", "--name-only").splitlines()) == {"a.py"}


def test_committed_junk_is_untracked_by_cleanup_commit(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, wi_svc, wt_svc = _item(db_conn, settings, commit_file="real.py")
    (wt / "__pycache__").mkdir()
    (wt / "__pycache__" / "x.pyc").write_bytes(b"\x00")
    _git(wt, "add", "-f", "__pycache__/x.pyc")
    _commit(wt, "oops pyc")
    assert hygiene.find_committed_junk(wt, "main") == ["__pycache__/x.pyc"]
    assert wt_svc.get_worktree_diff(wi.id)["generated_files"] == ["__pycache__/x.pyc"]

    res = wt_svc.remove_generated_files(wi.id, actor=ActorType.HUMAN)

    assert res["removed"] == ["__pycache__/x.pyc"]
    assert _git(wt, "log", "-1", "--format=%s") == "Remove generated files from branch"
    assert (wt / "__pycache__" / "x.pyc").exists()  # stays on disk
    assert "__pycache__/x.pyc" not in _git(wt, "ls-files")
    assert hygiene.find_committed_junk(wt, "main") == []
    assert "__pycache__/x.pyc" not in _git(temp_git_repo, "diff", "--name-only", f"main...{wi.branch_name}")
    # nothing left to do: second call is a no-op
    assert wt_svc.remove_generated_files(wi.id)["removed"] == []
    with pytest.raises(SecurityViolationError):
        wt_svc.remove_generated_files(wi.id, actor="agent")


def test_cleanup_runs_before_tests_and_before_merge(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _p, wi, wt, _wi_svc, wt_svc = _item(db_conn, settings, commit_file="real.py")
    (wt / "__pycache__").mkdir()
    (wt / "__pycache__" / "x.pyc").write_bytes(b"\x00")
    _git(wt, "add", "-f", "__pycache__/x.pyc")
    _commit(wt, "oops pyc")
    monkeypatch.setattr(WorktreeService, "_execute_test_command", staticmethod(lambda *a, **k: (0, "1 passed", 1)))
    monkeypatch.setattr(wt_mod, "detect_worktree_test_runner", lambda *a, **k: "pytest -q")
    res = wt_svc.run_worktree_tests(wi.id)
    assert res["head_sha"] == _git(wt, "rev-parse", "HEAD")
    assert hygiene.find_committed_junk(wt, "main") == []

    (wt / "other.pyc").write_bytes(b"\x00")
    _git(wt, "add", "-f", "other.pyc")
    _commit(wt, "another")
    result = wt_svc.merge_into_default(wi.id, actor=ActorType.HUMAN)
    assert result["removed_generated"] == ["other.pyc"]
    assert not (temp_git_repo / "other.pyc").exists() or "other.pyc" not in _git(temp_git_repo, "ls-files")


def test_info_exclude_updated_idempotently(db_conn, settings, temp_git_repo) -> None:
    exclude = temp_git_repo / ".git" / "info" / "exclude"
    before = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    assert "__pycache__/" not in before
    _item(db_conn, settings, commit_file=None, to_review=False)  # worktree creation
    after = exclude.read_text(encoding="utf-8")
    for pat in ("__pycache__/", "*.pyc", "node_modules/", ".venv/", "*.log"):
        assert after.splitlines().count(pat) == 1
    assert "dist/" not in after.splitlines() and "build/" not in after.splitlines()
    assert hygiene.ensure_info_exclude(temp_git_repo) is False
    assert exclude.read_text(encoding="utf-8") == after
    (temp_git_repo / "__pycache__").mkdir()
    (temp_git_repo / "__pycache__" / "a.pyc").write_bytes(b"\x00")
    assert _git(temp_git_repo, "status", "--porcelain") == ""


def test_junk_matching_rules() -> None:
    assert hygiene.is_junk_path("__pycache__/a.pyc")
    assert hygiene.is_junk_path("tests/__pycache__/")
    assert hygiene.is_junk_path("x/y/z.pyc")
    assert hygiene.is_junk_path("foo.egg-info/PKG-INFO")
    assert hygiene.is_junk_path("dist/a.js")
    assert not hygiene.is_junk_path("dist/a.js", keep_dirs={"dist"})
    assert not hygiene.is_junk_path("src/app.py")
    assert not hygiene.is_junk_path("distro/a.py")


# ------------------------------------------------------------------ Removing files during review


def _post(client, settings, wi_id, path, data, **kw):
    return client.post(
        f"/work-items/{wi_id}{path}",
        headers={"Origin": f"http://127.0.0.1:{settings.port}", "Accept": "application/json"},
        json=data,
        **kw,
    )


def test_remove_added_file_and_restore_modified_file(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, wi_svc, wt_svc = _item(db_conn, settings, commit_file="extra.py")
    (wt / "src.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    _git(wt, "add", "src.py")
    _commit(wt, "break src")
    client = _client(settings)
    files = {f["path"]: f["status"] for f in wt_svc.changed_files(wi.id)}
    assert files == {"extra.py": "A", "src.py": "M"}

    res = _post(client, settings, wi.id, "/files/remove", {"path": "extra.py"})
    assert res.status_code == 200
    assert not (wt / "extra.py").exists()
    assert _git(wt, "log", "-1", "--format=%s") == "Remove extra.py (review)"

    res = _post(client, settings, wi.id, "/files/remove", {"path": "src.py"})
    assert res.status_code == 200
    assert (wt / "src.py").read_text(encoding="utf-8") == (temp_git_repo / "src.py").read_text(encoding="utf-8")
    assert _git(wt, "log", "-1", "--format=%s") == "Restore src.py from main (review)"
    assert _git(wt, "status", "--porcelain") == ""
    assert wt_svc.changed_files(wi.id) == []

    # revertible like a step
    _git(wt, "-c", "user.name=T", "-c", "user.email=t@l", "revert", "HEAD", "--no-edit")
    assert (wt / "src.py").read_text(encoding="utf-8") != (temp_git_repo / "src.py").read_text(encoding="utf-8")


def test_restore_deleted_file(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, _s, wt_svc = _item(db_conn, settings, commit_file=None)
    _git(wt, "rm", "-q", "README.md")
    _commit(wt, "drop readme")
    assert {f["path"]: f["status"] for f in wt_svc.changed_files(wi.id)} == {"README.md": "D"}
    wt_svc.remove_file_from_branch(wi.id, "README.md")
    assert (wt / "README.md").read_text(encoding="utf-8") == "# Alpha App\n"


def test_binary_file_listed_and_removable(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, _s, wt_svc = _item(db_conn, settings, commit_file=None)
    (wt / "logo.png").write_bytes(b"\x89PNG\x00\x01\x02\xff")
    _git(wt, "add", "logo.png")
    _commit(wt, "add logo")
    files = wt_svc.changed_files(wi.id)
    assert files == [{"path": "logo.png", "status": "A", "binary": True}]
    wt_svc.remove_file_from_branch(wi.id, "logo.png")
    assert not (wt / "logo.png").exists()


@pytest.mark.parametrize("bad", ["../escape.txt", "a/../../x", "/etc/passwd", "C:/x.txt", ".env", ".git/config", "sub/.hidden"])
def test_remove_refuses_bad_paths(db_conn, settings, temp_git_repo, bad) -> None:
    _p, wi, wt, _s, wt_svc = _item(db_conn, settings)
    head = _git(wt, "rev-parse", "HEAD")
    with pytest.raises((ValidationError, SecurityViolationError)):
        wt_svc.remove_file_from_branch(wi.id, bad)
    assert _git(wt, "rev-parse", "HEAD") == head


def test_remove_refuses_unchanged_active_run_dirty_and_non_human(db_conn, settings, temp_git_repo) -> None:
    proj, wi, wt, _s, wt_svc = _item(db_conn, settings)
    head = _git(wt, "rev-parse", "HEAD")
    with pytest.raises(ValidationError, match="not changed"):
        wt_svc.remove_file_from_branch(wi.id, "README.md")
    with pytest.raises(SecurityViolationError):
        wt_svc.remove_file_from_branch(wi.id, "login.py", actor="agent")
    (wt / "login.py").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(ConflictError, match="uncommitted"):
        wt_svc.remove_file_from_branch(wi.id, "login.py")
    _git(wt, "checkout", "--", "login.py")
    RunService(db_conn).create_run(
        project_id=proj.id, workflow_type=WorkflowType.CONTINUE, execution_mode=ExecutionMode.READ_ONLY,
        work_item_id=wi.id, working_directory=wi.worktree_path or "",
    )
    with pytest.raises(ConflictError, match="run"):
        wt_svc.remove_file_from_branch(wi.id, "login.py")
    assert _git(wt, "rev-parse", "HEAD") == head and (wt / "login.py").exists()
    # route maps refusals to 409
    res = _post(_client(settings), settings, wi.id, "/files/remove", {"path": "login.py"})
    assert res.status_code == 409


def test_diff_panel_renders_file_controls(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, _s, _w = _item(db_conn, settings)
    (wt / "__pycache__").mkdir()
    (wt / "__pycache__" / "x.pyc").write_bytes(b"\x00")
    _git(wt, "add", "-f", "__pycache__/x.pyc")
    _commit(wt, "pyc")
    client = _client(settings)
    html = client.get(f"/work-items/{wi.id}/review-diff", headers={"HX-Request": "true"}).text
    assert "Remove from branch" in html and "Comment on file" in html
    assert "Remove generated files (1)" in html
    assert "Merge into main" not in html and "Merge manually instead" not in html  # merge lives in the card next-action row


# ------------------------------------------------------------------ File-level comments


def test_file_level_comment_saved_dispatched_and_in_context_pack(db_conn, settings, temp_git_repo) -> None:
    proj, wi, wt, _s, wt_svc = _item(db_conn, settings)
    client = _client(settings)
    res = _post(client, settings, wi.id, "/comments", {"file_path": "login.py", "line_number": 0, "comment_text": "Drop this file"})
    assert res.status_code == 201 and res.json()["line_number"] == 0
    # missing line number is still rejected
    assert _post(client, settings, wi.id, "/comments", {"file_path": "login.py", "comment_text": "x"}).status_code in (400, 422)

    svc = PRCommentService(db_conn)
    prompt = svc.format_review_comments_prompt(wi.id)
    assert "login.py" in prompt and "(whole file)" in prompt and "Drop this file" in prompt
    pack = ContextPacker(db_conn, settings).build_context_pack(proj.id, work_item_id=wi.id)
    entries = [e["entry"] for e in pack["untrusted_review_comments"]]
    assert entries == ["login.py (whole file) — Drop this file"]
    data = wt_svc.get_worktree_diff(wi.id)
    assert [c.line_number for c in data["comments"]] == [0]
    html = client.get(f"/work-items/{wi.id}/review-diff", headers={"HX-Request": "true"}).text
    assert "File comment (whole file)" in html and "Drop this file" in html


# ------------------------------------------------------------------ Text-mode delete_file


def test_text_mode_delete_file_inside_jail(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    (wt / "pkg").mkdir(parents=True)
    (wt / "pkg" / "old.py").write_text("x\n", encoding="utf-8")
    (wt / ".env").write_text("SECRET=1\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("keep\n", encoding="utf-8")
    ap = TextToolCallApplier(wt)

    def call(name, path):
        return ap.apply_call({"name": name, "arguments": {"path": path}})

    assert call("delete_file", "pkg/old.py").applied is True
    assert not (wt / "pkg" / "old.py").exists()
    assert call("remove_file", "pkg/old.py").reason == "file does not exist"
    for bad in ("../outside.txt", str(outside), ".env", ".git/config", "pkg"):
        out = call("delete_file", bad)
        assert out.applied is False, bad
    assert outside.exists() and (wt / ".env").exists()
