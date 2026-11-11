"""The Hermes text-output writer must refuse dotfiles, .git and oversize content."""

from __future__ import annotations

import json
from pathlib import Path

from app.agents.hermes import extract_and_apply_workspace_writes


def _call(path: str, content: str) -> str:
    return "```json\n" + json.dumps({"name": "write_file", "arguments": {"path": path, "content": content}}) + "\n```"


def test_dotfiles_and_git_are_refused(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    text = "\n".join(
        [
            _call(".env", "SECRET=1"),
            _call(".git/config", "[core]"),
            _call(".github/workflows/x.yml", "on: push"),
            _call("ok.py", "print('ok')\n"),
        ]
    )
    written = extract_and_apply_workspace_writes(text, tmp_path)
    assert written == ["ok.py"]
    assert not (tmp_path / ".env").exists()
    assert not (tmp_path / ".github").exists()
    assert (tmp_path / ".git" / "config").exists() is False


def test_oversize_content_refused(tmp_path: Path) -> None:
    written = extract_and_apply_workspace_writes(_call("big.txt", "x" * (300 * 1024)), tmp_path)
    assert written == []
    assert not (tmp_path / "big.txt").exists()


def test_existing_crlf_file_keeps_crlf(tmp_path: Path) -> None:
    target = tmp_path / "todo.py"
    target.write_bytes(b"a = 1\r\nb = 2\r\n")
    written = extract_and_apply_workspace_writes(_call("todo.py", "a = 1\nb = 3\n"), tmp_path)
    assert written == ["todo.py"]
    assert target.read_bytes() == b"a = 1\r\nb = 3\r\n"
