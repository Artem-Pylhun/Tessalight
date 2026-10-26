"""Tests for isolated worktree automated test runner and PR review drawer integration."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import sys

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.main import create_app
from app.models import ActorType, WorkItemKind, WorkItemStatus
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService
from app.services.worktrees import (
    WorktreeService,
    _WORKTREE_TEST_CACHE,
    detect_worktree_test_runner,
)


def test_detect_worktree_test_runner_heuristics_and_custom_override(tmp_path: Path) -> None:
    # 1. Custom override on project always wins
    assert detect_worktree_test_runner(tmp_path, "make test") == "make test"

    # 2. C# / .NET detection
    cs_dir = tmp_path / "dotnet_project"
    cs_dir.mkdir()
    (cs_dir / "App.csproj").write_text("<Project />", encoding="utf-8")
    assert detect_worktree_test_runner(cs_dir) == "dotnet test"

    # 3. Node.js detection
    node_dir = tmp_path / "node_project"
    node_dir.mkdir()
    (node_dir / "package.json").write_text("{}", encoding="utf-8")
    assert detect_worktree_test_runner(node_dir) == "npm test"

    # 4. Rust detection
    rust_dir = tmp_path / "rust_project"
    rust_dir.mkdir()
    (rust_dir / "Cargo.toml").write_text("[package]", encoding="utf-8")
    assert detect_worktree_test_runner(rust_dir) == "cargo test"

    # 5. Go detection
    go_dir = tmp_path / "go_project"
    go_dir.mkdir()
    (go_dir / "go.mod").write_text("module example.com/app", encoding="utf-8")
    assert detect_worktree_test_runner(go_dir) == "go test ./..."

    # 6. Python detection
    py_dir = tmp_path / "python_project"
    py_dir.mkdir()
    (py_dir / "pyproject.toml").write_text("[project]", encoding="utf-8")
    runner = detect_worktree_test_runner(py_dir)
    assert "pytest" in runner


def test_run_worktree_tests_pass_fail_and_cache(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    tmp_path: Path,
) -> None:
    proj_svc = ProjectService(db_conn, settings)
    proj = proj_svc.register_project(
        name="Test Runner Project",
        repo_path="$CODE_ROOT/alpha-app",
        test_command=f'"{sys.executable}" -c "print(\'ALL TESTS PASSED\')"',
    )

    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(
        project_id=proj.id,
        title="Automated Test Runner Feature",
        kind=WorkItemKind.FEATURE,
    )
    wi_svc.transition_status(wi.id, WorkItemStatus.READY, actor=ActorType.HUMAN)
    wi_svc.transition_status(wi.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)

    wt_svc = WorktreeService(db_conn, settings)
    wi = wt_svc.ensure_worktree(wi.id)
    assert wi.worktree_path is not None

    # 1. Execute passing tests
    pass_res = wt_svc.run_worktree_tests(wi.id)
    assert pass_res["passed"] is True
    assert pass_res["exit_code"] == 0
    assert "ALL TESTS PASSED" in pass_res["output"]
    assert pass_res["duration_ms"] >= 0
    assert _WORKTREE_TEST_CACHE[wi.id]["passed"] is True

    # 2. Included in get_worktree_diff
    diff_data = wt_svc.get_worktree_diff(wi.id)
    assert diff_data["last_test_result"] is not None
    assert diff_data["last_test_result"]["passed"] is True
    assert diff_data["detected_test_command"] == proj.test_command

    # 3. Execute failing custom test
    fail_res = wt_svc.run_worktree_tests(
        wi.id,
        custom_command=f'"{sys.executable}" -c "import sys; print(\'FAIL: Assert error\'); sys.exit(2)"',
    )
    assert fail_res["passed"] is False
    assert fail_res["exit_code"] == 2
    assert "FAIL: Assert error" in fail_res["output"]
    assert _WORKTREE_TEST_CACHE[wi.id]["passed"] is False

    # 4. Timeout handling
    timeout_res = wt_svc.run_worktree_tests(
        wi.id,
        custom_command=f'"{sys.executable}" -c "import time; time.sleep(5)"',
        timeout_sec=1,
    )
    assert timeout_res["passed"] is False
    assert timeout_res["exit_code"] == 124
    assert "timed out" in timeout_res["output"]
