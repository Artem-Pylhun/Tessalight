"""Test-run classification (passed / failed / setup_error), runner fallback, and the step-chain reaction."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

from app.cli import main as cli_main
from app.models import TaskStatus, WorkItemStatus
from app.services import worktrees as wt_mod
from app.services.projects import ProjectService
from app.services.step_chain import VERIFY_FAILED_PREFIX
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService
from app.services.worktrees import (
    WorktreeService,
    classify_test_result,
    detect_worktree_test_runner,
    fallback_test_command,
)
from tests.test_step_chain import (
    ScriptedAdapter,
    _card,
    _client,
    _post,
    _runs,
    _setup,
    _use_adapter,
)

PYTEST_NO_TESTS = "============ no tests ran in 0.01s ============"
UNITTEST_NOT_IMPORTABLE = (
    "Traceback (most recent call last):\n  File \"unittest/loader.py\", line 1\n"
    "ImportError: Start directory is not importable: 'C:\\\\proj\\\\tests'"
)
SETUP_CMD = "python -c \"import sys; sys.stderr.write('ImportError: Start directory is not importable: tests'); sys.exit(1)\""


@pytest.mark.parametrize(
    ("command", "code", "output", "status"),
    [
        ("pytest", 0, "3 passed in 0.1s", "passed"),
        ("pytest", 5, PYTEST_NO_TESTS, "setup_error"),
        ("python -m pytest -q", 4, "ERROR: file or directory not found: tests/x.py", "setup_error"),
        ("python -m pytest -q", 1, "C:\\py\\python.exe: No module named pytest", "setup_error"),
        ("pytest", 1, "'pytest' is not recognized as an internal or external command", "setup_error"),
        ("pytest", 127, "sh: 1: pytest: not found", "setup_error"),
        ("pytest", 1, "Failed to execute test runner: [WinError 2] The system cannot find the file", "setup_error"),
        ("python -m unittest discover -s tests -t .", 1, UNITTEST_NOT_IMPORTABLE, "setup_error"),
        (
            "python -m unittest discover -s tests",
            1,
            "ERROR: tests (unittest.loader._FailedTest.tests)\nImportError: Failed to import test module: tests\n\n"
            "Ran 1 test in 0.000s\n\nFAILED (errors=1)",
            "setup_error",
        ),
        ("python -m unittest discover", 5, "Ran 0 tests in 0.000s\n\nNO TESTS RAN", "setup_error"),
        ("python -m unittest discover", 0, "Ran 0 tests in 0.000s\n\nOK", "setup_error"),
        ("npm test", 1, "npm error Missing script: \"test\"", "setup_error"),
        ("go test ./...", 1, "go: warning: \"./...\" matched no packages\nno Go files in C:\\x", "setup_error"),
        ("cargo test", 101, "error: could not find `Cargo.toml` in `C:\\x` or any parent directory", "setup_error"),
        ("pytest", 1, "1 failed, 2 passed in 0.2s\nassert 1 == 2", "failed"),
        (
            "python -m unittest discover -s tests",
            1,
            "ERROR: test_todo (unittest.loader._FailedTest.test_todo)\n"
            "ImportError: Failed to import test module: test_todo\n"
            "ImportError: cannot import name 'count_items' from 'todo' (todo.py)\n\n"
            "Ran 1 test in 0.000s\n\nFAILED (errors=1)",
            "failed",
        ),
        (
            "python -m unittest discover -s tests",
            1,
            "FAIL: test_add\nAssertionError: 3 != 4\n\nRan 4 tests in 0.01s\n\nFAILED (failures=1)",
            "failed",
        ),
        ("pytest", 2, "ModuleNotFoundError: No module named 'todo'\n1 error in 0.1s", "failed"),
        ("pytest", 124, "Test execution timed out after 120 seconds.", "failed"),
    ],
)
def test_classification_table(command: str, code: int, output: str, status: str) -> None:
    got, reason = classify_test_result(command, code, output)
    assert got == status
    assert bool(reason) == (status == "setup_error")


def test_run_result_has_status_command_source_and_keeps_passed(db_conn, settings, temp_git_repo) -> None:
    proj, wi, _ = _setup(db_conn, settings, temp_git_repo, ["Alpha"], status="IN_PROGRESS", test_command=SETUP_CMD)
    svc = WorktreeService(db_conn, settings)
    svc.ensure_worktree(wi.id)
    res = svc.run_worktree_tests(wi.id)
    assert res["status"] == "setup_error" and res["passed"] is False
    assert "not importable" in res["reason"]
    assert res["command_source"] == "project setting"
    ok = svc.run_worktree_tests(wi.id, custom_command=f'"{sys.executable}" -c "print(1)"')
    assert ok["status"] == "passed" and ok["passed"] is True
    bad = svc.run_worktree_tests(wi.id, custom_command=f'"{sys.executable}" -c "import sys; sys.exit(3)"')
    assert bad["status"] == "failed" and bad["passed"] is False


def test_plain_python_picks_unittest_when_pytest_missing(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(wt_mod, "pytest_importable", lambda exe: False)
    assert detect_worktree_test_runner(tmp_path) == "python -m unittest discover -s tests"
    monkeypatch.setattr(wt_mod, "pytest_importable", lambda exe: True)
    assert detect_worktree_test_runner(tmp_path) == "python -m pytest -q"

    root = tmp_path / "rootlevel"
    root.mkdir()
    (root / "test_b.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(wt_mod, "pytest_importable", lambda exe: False)
    assert detect_worktree_test_runner(root) == "python -m unittest discover -s ."
    # Project setting always wins, even for plain python repos.
    assert detect_worktree_test_runner(root, "make test") == "make test"


def test_pytest_probe_is_cached_per_executable(monkeypatch) -> None:
    calls: list[list[str]] = []

    class _P:
        returncode = 0

    def fake_run(argv, **kw):
        calls.append(argv)
        assert kw.get("shell") is False
        return _P()

    wt_mod._PYTEST_PROBE_CACHE.pop("fake-python", None)
    monkeypatch.setattr(wt_mod.subprocess, "run", fake_run)
    assert wt_mod.pytest_importable("fake-python") is True
    assert wt_mod.pytest_importable("fake-python") is True
    assert calls == [["fake-python", "-c", "import pytest"]]
    wt_mod._PYTEST_PROBE_CACHE.pop("fake-python", None)


def test_fallback_command_choices(tmp_path: Path, monkeypatch) -> None:
    assert fallback_test_command(tmp_path, "pytest") == ""  # no python tests: nothing to fall back to
    (tmp_path / "test_a.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(wt_mod, "pytest_importable", lambda exe: False)
    assert fallback_test_command(tmp_path, "pytest") == "python -m unittest discover -s ."
    assert fallback_test_command(tmp_path, "python -m unittest discover -s .") == ""
    monkeypatch.setattr(wt_mod, "pytest_importable", lambda exe: True)
    assert fallback_test_command(tmp_path, "python -m unittest discover -s .") == "python -m pytest -q"
    assert fallback_test_command(tmp_path, "npm test") == ""


def test_detected_command_setup_error_retries_with_fallback(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _, wi, _ = _setup(db_conn, settings, temp_git_repo, ["Alpha"], status="IN_PROGRESS")  # no project command
    svc = WorktreeService(db_conn, settings)
    wi = svc.ensure_worktree(wi.id)
    wt = Path(wi.worktree_path)
    (wt / "test_ok.py").write_text(
        "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(wt_mod, "detect_worktree_test_runner", lambda p, c="": "python -m pytest --no-such-flag-xyz")
    monkeypatch.setattr(wt_mod, "pytest_importable", lambda exe: False)
    res = svc.run_worktree_tests(wi.id)
    assert res["status"] == "passed"
    assert res["command"] == "python -m unittest discover -s ."  # the command that actually ran
    assert res["fallback_from"] == "python -m pytest --no-such-flag-xyz"
    assert res["command_source"] == "auto-detected"


def test_chain_setup_error_keeps_step_skips_tests_and_warns(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta"], test_command=SETUP_CMD)
    adapter = ScriptedAdapter()
    _use_adapter(monkeypatch, adapter)
    client = _client(settings)
    client.get("/")
    _post(client, f"/work-items/{wi.id}/implement-plan", json=True)

    assert adapter.seen == ["Alpha", "Beta"]  # the chain was NOT stopped
    tsvc = TaskService(db_conn)
    assert all(tsvc.get_task(t.id).status == TaskStatus.DONE for t in tasks)
    runs = _runs(db_conn, wi.id)
    assert all(r["status"] == "COMPLETED" for r in runs)
    assert not any(VERIFY_FAILED_PREFIX in (r["error_message"] or "") for r in runs)

    item = WorkItemService(db_conn).get_work_item(wi.id)
    assert item.status == WorkItemStatus.READY_FOR_REVIEW  # moved on, never DONE
    reason = db_conn.execute(
        "SELECT detail_json FROM work_item_events WHERE work_item_id = ? AND to_status = 'READY_FOR_REVIEW'",
        (wi.id,),
    ).fetchone()["detail_json"]
    assert "test command error" in reason and "not importable" in reason

    trace = db_conn.execute(
        "SELECT payload_json FROM trace_events WHERE run_id = ? AND payload_json LIKE '%tests_skipped%'",
        (runs[0]["id"],),
    ).fetchone()
    assert trace is not None and "tests were skipped" in trace["payload_json"]

    html = client.get("/").text
    card = _card(html, wi.id)
    assert "Tests failed" not in card
    assert "Test command couldn&#39;t run" in card or "Test command couldn't run" in card
    assert 'data-hint="tests-skipped"' in card
    assert 'data-warning="tests-skipped-1"' in card
    assert "Not tested" in card


def test_chain_real_failure_still_stops(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    cmd = "python -c \"import sys; print('1 failed, 0 passed'); sys.exit(1)\""
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta"], test_command=cmd)
    adapter = ScriptedAdapter()
    _use_adapter(monkeypatch, adapter)
    client = _client(settings)
    client.get("/")
    _post(client, f"/work-items/{wi.id}/implement-plan", json=True)
    assert adapter.seen == ["Alpha"]
    assert "Tests failed after step 1" in _runs(db_conn, wi.id)[0]["error_message"]


def test_card_shows_command_source_and_change_form_saves_and_clears(
    db_conn, settings, temp_git_repo, monkeypatch
) -> None:
    proj, wi, _ = _setup(db_conn, settings, temp_git_repo, ["Alpha"], status="IN_PROGRESS")
    wi = WorktreeService(db_conn, settings).ensure_worktree(wi.id)
    (Path(wi.worktree_path) / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    client = _client(settings)
    client.get("/")
    card = _card(client.get("/").text, wi.id)
    assert "data-testcmd-for" in card and "(auto-detected)" in card
    assert f'action="/projects/{proj.id}/test-command"' in card

    back = f"/?view=workstation&wi={wi.id}"
    resp = client.post(
        f"/projects/{proj.id}/test-command",
        data={"test_command": "make check", "return_to": back},
        headers={"Origin": f"http://127.0.0.1:{client.base_url.port}"},
        follow_redirects=False,
    )
    assert resp.status_code == 303 and resp.headers["location"].startswith("/?view=workstation")
    assert ProjectService(db_conn, settings).get_project(proj.id).test_command == "make check"
    card = _card(client.get("/").text, wi.id)
    assert "<code>make check</code> (project setting)" in card

    resp = client.post(
        f"/projects/{proj.id}/test-command",
        data={"test_command": "", "return_to": back},
        headers={"Origin": f"http://127.0.0.1:{client.base_url.port}"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert ProjectService(db_conn, settings).get_project(proj.id).test_command == ""
    assert "(auto-detected)" in _card(client.get("/").text, wi.id) or "no test command detected" in _card(
        client.get("/").text, wi.id
    )


def test_cli_project_update_empty_test_cmd_clears(db_conn, settings, temp_git_repo) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Cli", repo_path="$CODE_ROOT/alpha-app", test_command="make check"
    )
    code = cli_main(["project", "update", str(proj.id), "--test-cmd", ""], settings=settings)
    assert code == 0
    assert ProjectService(db_conn, settings).get_project(proj.id).test_command == ""


def test_service_empty_string_clears_but_none_keeps(db_conn, settings, temp_git_repo) -> None:
    svc = ProjectService(db_conn, settings)
    proj = svc.register_project(name="Svc", repo_path="$CODE_ROOT/alpha-app", test_command="make check")
    assert svc.update_project(proj.id, preferred_adapter="noop").test_command == "make check"
    assert svc.update_project(proj.id, test_command="").test_command == ""
