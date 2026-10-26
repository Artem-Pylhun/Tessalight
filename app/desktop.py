"""Standalone local desktop window launcher for Tessella (chromeless Edge/Chromium App Mode)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser

from app.config import Settings, validate_loopback_host


def find_app_mode_browser() -> str | None:
    """Locate Microsoft Edge or Chromium binary capable of chromeless '--app=' desktop windows."""
    override = os.environ.get("TESSELLA_DESKTOP_BIN", "").strip()
    if override:
        cand = Path(override)
        if cand.exists():
            return str(cand)
        which_override = shutil.which(override)
        if which_override:
            return which_override

    candidates: list[Path] = []
    if sys.platform == "win32":
        prog_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        prog_x64 = os.environ.get("ProgramFiles", r"C:\Program Files")
        local_app = os.environ.get("LOCALAPPDATA", "")

        candidates.extend(
            [
                Path(prog_x86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                Path(prog_x64) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                Path(prog_x64) / "Google" / "Chrome" / "Application" / "chrome.exe",
                Path(prog_x86) / "Google" / "Chrome" / "Application" / "chrome.exe",
                Path(prog_x64) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
            ]
        )
        if local_app:
            candidates.extend(
                [
                    Path(local_app) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                    Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe",
                ]
            )

    for path in candidates:
        if path.exists() and path.is_file():
            return str(path)

    for binary_name in ("msedge", "microsoft-edge", "google-chrome", "chromium", "chrome", "brave"):
        found = shutil.which(binary_name)
        if found:
            return found

    return None


def build_desktop_window_command(
    browser_bin: str,
    app_url: str,
    profile_dir: Path,
    *,
    width: int = 1480,
    height: int = 940,
) -> list[str]:
    """Construct fixed argument list for standalone chromeless desktop window."""
    return [
        browser_bin,
        f"--app={app_url}",
        f"--user-data-dir={profile_dir}",
        f"--window-size={width},{height}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
    ]


def wait_for_healthz(health_url: str, *, timeout_seconds: float = 10.0) -> bool:
    """Poll localhost /healthz until server is ready to accept connections."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            req = urllib.request.Request(health_url, method="GET")
            with urllib.request.urlopen(req, timeout=0.5) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            time.sleep(0.08)
    return False


def launch_desktop_app(settings: Settings) -> int:
    """Start loopback FastAPI server + RunWorker and open standalone Windows desktop window."""
    validate_loopback_host(settings.host)

    app_url = f"http://{settings.host}:{settings.port}"
    health_url = f"{app_url}/healthz"

    # If Tessella server is already active, activate existing window or open client window
    if wait_for_healthz(health_url, timeout_seconds=0.3):
        if sys.platform == "win32":
            try:
                from app.tray_windows import focus_tessella_window
                if focus_tessella_window():
                    print(f"Tessella is already running at {app_url} (activated existing window).")
                    return 0
            except Exception:
                pass

        browser_bin = find_app_mode_browser()
        if browser_bin:
            profile_dir = settings.data_dir / "desktop-window-profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            cmd = build_desktop_window_command(browser_bin, app_url, profile_dir)
            subprocess.Popen(
                cmd,
                shell=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            print(f"Connected to running Tessella instance at {app_url}.")
            return 0
        webbrowser.open(app_url)
        return 0

    import uvicorn
    from app.main import create_app

    app = create_app(settings, start_worker=True)
    uv_config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level="warning",
    )
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    server_thread = threading.Thread(
        target=server.run,
        daemon=True,
        name="tessella-desktop-server",
    )
    server_thread.start()

    tray_companion: Any = None
    try:
        if not wait_for_healthz(health_url, timeout_seconds=12.0):
            print(f"Error: Local server failed to start on {app_url}", file=sys.stderr)
            return 1

        if sys.platform == "win32":
            try:
                from app.tray_windows import WindowsTrayCompanion, focus_tessella_window, hide_tessella_window
                tray_companion = WindowsTrayCompanion(
                    on_open=focus_tessella_window,
                    on_minimize=hide_tessella_window,
                    on_exit=lambda: setattr(server, "should_exit", True),
                )
                tray_companion.start()
                print("System Tray icon active. Press Ctrl+Alt+T anytime to summon Tessella.")
            except Exception:
                pass

        browser_bin = find_app_mode_browser()
        if browser_bin:
            profile_dir = settings.data_dir / "desktop-window-profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            cmd = build_desktop_window_command(browser_bin, app_url, profile_dir)
            print(f"Tessella Desktop App running at {app_url} (close window to exit or press Ctrl+Alt+T)...")
            window_proc = subprocess.Popen(
                cmd,
                shell=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                window_proc.wait()
            except KeyboardInterrupt:
                window_proc.terminate()
        else:
            print(f"Tessella running at {app_url} (press Ctrl+C to stop)...")
            webbrowser.open(app_url)
            while server_thread.is_alive() and not server.should_exit:
                time.sleep(0.3)
    except KeyboardInterrupt:
        pass
    finally:
        if tray_companion is not None:
            tray_companion.stop()
        server.should_exit = True
        app.state.worker.stop()
        server_thread.join(timeout=3.0)

    return 0
