"""Unit tests for multi-project workspace tabs, voice dictation assets, and SSE stream route."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from app.api.deps import templates
from app.config import Settings
from app.models import Project
from app.services.projects import ProjectService


def test_multi_project_workspace_tabs_rendering_and_focus(
    settings: Settings,
    db_conn: sqlite3.Connection,
) -> None:
    proj_svc = ProjectService(db_conn, settings)
    p1 = proj_svc.register_project(
        name="Alpha Workspace",
        repo_path="$CODE_ROOT/alpha",
        alias="alpha",
        focus=True,
    )
    p2 = proj_svc.register_project(
        name="Beta Workspace",
        repo_path="$CODE_ROOT/beta",
        alias="beta",
        focus=False,
    )

    # 1. Render template directly with projects context
    html = templates.get_template("base.html").render(
        projects=[p1, p2],
        focused_project=p1,
    )
    assert "project-tabs-strip" in html
    assert "Alpha Workspace" in html
    assert "Beta Workspace" in html
    assert "project-tab-active" in html

    # 2. Focus Beta Workspace
    focused = proj_svc.focus_project(p2.id)
    assert focused is not None
    assert focused.id == p2.id
    assert focused.name == "Beta Workspace"

    # 3. Verify re-rendering with new focus
    html_after = templates.get_template("base.html").render(
        projects=[p1, p2],
        focused_project=focused,
    )
    assert "Beta Workspace" in html_after
    assert "project-tab-active" in html_after


def test_static_voice_and_stream_assets_exist_and_valid() -> None:
    static_dir = Path("app/ui/static")

    # 1. Voice dictation asset
    voice_js = static_dir / "voice-input.js"
    assert voice_js.exists() and voice_js.is_file()
    voice_text = voice_js.read_text(encoding="utf-8")
    assert "SpeechRecognition" in voice_text
    assert "voice-listening" in voice_text

    # 2. SSE stream asset
    stream_js = static_dir / "sse-stream.js"
    assert stream_js.exists() and stream_js.is_file()
    stream_text = stream_js.read_text(encoding="utf-8")
    assert "EventSource" in stream_text
    assert "live-stream-box" in stream_text
