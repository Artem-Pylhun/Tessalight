"""Stage 5 tests: CLI commands init, doctor, project add/list/focus, work-item add/list, serve."""

from __future__ import annotations

from typing import Any

import pytest

from app.cli import main
from app.config import Settings


def test_cli_init_and_doctor(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    rc_init = main(["init"], settings=settings)
    assert rc_init == 0
    assert settings.db_path.exists()
    assert settings.worktrees_dir.exists()
    out_init = capsys.readouterr().out
    assert "Initialized Tessella" in out_init

    rc_doc = main(["doctor"], settings=settings)
    assert rc_doc == 0
    out_doc = capsys.readouterr().out
    assert "[OK] SQLite" in out_doc
    assert "journal_mode=wal" in out_doc


def test_cli_project_and_work_item_commands(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["init"], settings=settings)
    capsys.readouterr()

    # Work-item add without a project returns non-zero
    rc_err = main(["work-item", "add", "Orphan item"], settings=settings)
    assert rc_err == 1
    assert "No focused project" in capsys.readouterr().err

    # Add two projects
    assert (
        main(
            [
                "project",
                "add",
                "Alpha App",
                "--repo",
                "$CODE_ROOT/alpha-app",
                "--alias",
                "alpha",
                "--obsidian",
                "Projects/Alpha",
            ],
            settings=settings,
        )
        == 0
    )
    capsys.readouterr()

    assert (
        main(
            [
                "project",
                "add",
                "Beta App",
                "--repo",
                "$CODE_ROOT/beta-app",
                "--alias",
                "beta",
            ],
            settings=settings,
        )
        == 0
    )
    capsys.readouterr()

    # Switch focus to beta via alias
    assert main(["project", "focus", "beta"], settings=settings) == 0
    assert "Beta App" in capsys.readouterr().out

    # List projects shows * next to Beta App
    assert main(["project", "list"], settings=settings) == 0
    proj_list_out = capsys.readouterr().out
    for line in proj_list_out.splitlines():
        if "Beta App" in line:
            assert line.startswith("*")
        if "Alpha App" in line:
            assert not line.startswith("*")

    # Add work items to focused project (Beta) and explicit project (Alpha)
    assert (
        main(
            ["work-item", "add", "Implement CLI", "--kind", "feature"],
            settings=settings,
        )
        == 0
    )
    capsys.readouterr()

    assert (
        main(
            ["work-item", "add", "Fix bug", "--project", "alpha", "--kind", "bug"],
            settings=settings,
        )
        == 0
    )
    capsys.readouterr()

    # List work items for Beta (focused)
    assert main(["work-item", "list"], settings=settings) == 0
    wi_beta = capsys.readouterr().out
    assert "Implement CLI" in wi_beta
    assert "Fix bug" not in wi_beta

    # List work items for Alpha
    assert main(["work-item", "list", "--project", "alpha"], settings=settings) == 0
    wi_alpha = capsys.readouterr().out
    assert "Fix bug" in wi_alpha


def test_cli_serve_enforces_localhost_only(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Non-loopback host must fail before starting server
    rc_bad = main(["serve", "--host", "0.0.0.0", "--port", "8780"], settings=settings)
    assert rc_bad == 1
    assert "non-loopback" in capsys.readouterr().err

    # Loopback host invokes uvicorn.run with 127.0.0.1:8780
    captured: dict[str, Any] = {}

    def _fake_uvicorn_run(app: Any, *, host: str, port: int) -> None:
        captured["app"] = app
        captured["host"] = host
        captured["port"] = port

    import uvicorn

    monkeypatch.setattr(uvicorn, "run", _fake_uvicorn_run)
    rc_ok = main(["serve", "--host", "127.0.0.1", "--port", "8780"], settings=settings)
    assert rc_ok == 0
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8780
