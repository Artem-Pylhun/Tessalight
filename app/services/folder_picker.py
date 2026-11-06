"""Native Windows folder picker helper with zero external dependencies."""

from __future__ import annotations

import logging
from pathlib import Path
import subprocess
import sys

logger = logging.getLogger(__name__)


def pick_folder_native(
    title: str = "Select Folder",
    initial_dir: str | None = None,
) -> str | None:
    """Prompt the user with a native Windows folder browser dialog.

    Tries standard library tkinter first with -topmost to bring to front.
    Falls back to PowerShell System.Windows.Forms.FolderBrowserDialog.
    Returns the resolved string path or None if cancelled.
    """
    init_path = None
    if initial_dir and initial_dir.strip():
        candidate = Path(initial_dir.strip()).expanduser()
        if candidate.exists() and candidate.is_dir():
            init_path = str(candidate.resolve())

    # Method 1: Python tkinter standard library
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        # Bring dialog to foreground in front of the browser
        root.attributes("-topmost", True)
        root.lift()
        root.focus_force()

        selected = filedialog.askdirectory(
            title=title,
            initialdir=init_path,
        )
        root.destroy()
        if selected and str(selected).strip():
            return str(Path(selected).resolve())
        return None
    except Exception as exc:
        logger.warning("tkinter folder dialog failed or unavailable: %s", exc)

    # Method 2: Windows PowerShell Forms dialog fallback (Windows only)
    if sys.platform == "win32":
        try:
            ps_script = (
                "[System.Reflection.Assembly]::LoadWithPartialName('System.Windows.Forms') | Out-Null; "
                "$f = New-Object System.Windows.Forms.FolderBrowserDialog; "
                f"$f.Description = '{title}'; "
                "$f.ShowNewFolderButton = $true; "
            )
            if init_path:
                escaped_path = init_path.replace("'", "''")
                ps_script += f"$f.SelectedPath = '{escaped_path}'; "
            ps_script += (
                "if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { "
                "Write-Output $f.SelectedPath "
                "}"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True,
                text=True,
                shell=False,
                check=False,
                timeout=60,
            )
            out = res.stdout.strip()
            if out and Path(out).exists():
                return str(Path(out).resolve())
        except Exception as exc:
            logger.warning("PowerShell folder browser dialog failed: %s", exc)

    return None
