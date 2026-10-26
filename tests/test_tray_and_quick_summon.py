"""Tests for Windows system tray minimization, global hotkey registration, and quick summon."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

from app.cli import build_parser, main as cli_main
from app.config import Settings
from app.tray_windows import (
    HOTKEY_ID,
    WindowsTrayCompanion,
    find_tessella_hwnds,
    focus_tessella_window,
    hide_tessella_window,
    toggle_tessella_window,
)


def test_cli_parser_supports_open_subcommand() -> None:
    parser = build_parser()
    parsed = parser.parse_args(["open", "--port", "8780"])
    assert parsed.command == "open"
    assert parsed.port == 8780


def test_window_focus_and_hide_safe_execution() -> None:
    # Safe to call on any environment without crashing or raising exceptions
    hwnds = find_tessella_hwnds()
    assert isinstance(hwnds, list)

    focused = focus_tessella_window()
    assert isinstance(focused, bool)

    hidden = hide_tessella_window()
    assert isinstance(hidden, bool)

    toggled = toggle_tessella_window()
    assert isinstance(toggled, bool)


def test_windows_tray_companion_lifecycle() -> None:
    events: list[str] = []

    tray = WindowsTrayCompanion(
        on_open=lambda: events.append("open"),
        on_minimize=lambda: events.append("minimize"),
        on_exit=lambda: events.append("exit"),
        tooltip="Test Tray Tooltip",
    )

    tray.start(run_loop=False)
    assert tray._running is True or sys.platform != "win32"

    if sys.platform == "win32":
        # Trigger handlers directly to verify routing
        tray._on_open()
        assert "open" in events
        tray._on_minimize()
        assert "minimize" in events

    tray.stop()
    assert tray._running is False


def test_windows_tray_companion_message_loop_thread() -> None:
    events: list[str] = []
    tray = WindowsTrayCompanion(
        on_open=lambda: events.append("open"),
        on_minimize=lambda: events.append("minimize"),
        on_exit=lambda: events.append("exit"),
        tooltip="Test Threaded Tray",
    )
    tray.start(run_loop=True)
    if sys.platform == "win32":
        import time
        time.sleep(0.1)
        assert tray._thread is not None
        assert tray._thread.is_alive()

    tray.stop()
    if sys.platform == "win32" and tray._thread:
        tray._thread.join(timeout=1.0)
        assert not tray._thread.is_alive()

