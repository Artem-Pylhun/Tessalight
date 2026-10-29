"""Unit and integration tests for Local Voice Commands and Hands-Free Shortcuts."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.main import create_app


def test_voice_input_js_contains_command_handlers_and_chime() -> None:
    js_path = Path("app/ui/static/voice-input.js")
    assert js_path.exists(), "voice-input.js must exist in app/ui/static/"
    content = js_path.read_text(encoding="utf-8")

    # 1. Action phrases check
    assert "run tests" in content
    assert "test worktree" in content
    assert "sync main" in content
    assert "pull main" in content
    assert "focus " in content
    assert "review pr" in content

    # 2. Audio chime synthesizer check (zero cloud, Web Audio API)
    assert "AudioContext" in content
    assert "createOscillator" in content
    assert "createGain" in content
    assert "playAudioChime" in content

    # 3. Toast visual feedback check
    assert "showToast" in content
    assert "Voice Command:" in content

    # 4. Fallback to standard dictation
    assert "activeTarget.value" in content

    # 5. Global API export
    assert "window.TessellaVoice" in content


def test_voice_static_file_and_dashboard_integration(settings: Settings) -> None:
    app = create_app(settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")

    # Verify static file route
    res = client.get("/static/voice-input.js")
    assert res.status_code == 200
    assert "text/javascript" in res.headers.get("Content-Type", "") or "application/javascript" in res.headers.get("Content-Type", "")
    assert "handleVoiceCommand" in res.text

    # Verify dashboard loads voice-input script
    client.get("/")
    dash_res = client.get("/")
    assert dash_res.status_code == 200
    assert "voice-input.js" in dash_res.text
