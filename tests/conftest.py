"""Shared pytest fixtures using isolated temporary directories, Git repos, and vaults."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import sqlite3
import subprocess

import pytest
try:
    import _pytest.pathlib
    _orig_cleanup = _pytest.pathlib.cleanup_dead_symlinks
    def _safe_cleanup(root: Path) -> None:
        try:
            _orig_cleanup(root)
        except Exception:
            pass
    _pytest.pathlib.cleanup_dead_symlinks = _safe_cleanup

    _orig_cleanup_numbered = _pytest.pathlib.cleanup_numbered_dir
    def _safe_cleanup_numbered(root: Path, prefix: str, keep: int, lock_timeout: float) -> None:
        try:
            _orig_cleanup_numbered(root, prefix, keep, lock_timeout)
        except Exception:
            pass
    _pytest.pathlib.cleanup_numbered_dir = _safe_cleanup_numbered
except Exception:
    pass

from app.config import Settings
from app.db import connect_db, init_db



def _git(repo: Path, *args: str) -> None:
    res = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git {args} failed: {res.stderr}")


@pytest.fixture
def temp_roots(tmp_path: Path) -> dict[str, Path]:
    data_dir = tmp_path / "data"
    code_root = tmp_path / "code"
    vault_root = tmp_path / "vault"
    worktrees_dir = data_dir / "worktrees"
    for folder in (data_dir, code_root, vault_root, worktrees_dir):
        folder.mkdir(parents=True, exist_ok=True)
    return {
        "data_dir": data_dir,
        "code_root": code_root,
        "vault_root": vault_root,
        "worktrees_dir": worktrees_dir,
        "db_path": data_dir / "tessella.db",
    }


@pytest.fixture
def settings(temp_roots: dict[str, Path]) -> Settings:
    return Settings(
        data_dir=temp_roots["data_dir"],
        db_path=temp_roots["db_path"],
        worktrees_dir=temp_roots["worktrees_dir"],
        code_root=temp_roots["code_root"],
        vault_root=temp_roots["vault_root"],
        host="127.0.0.1",
        port=8780,
    )


@pytest.fixture
def db_conn(settings: Settings) -> Iterator[sqlite3.Connection]:
    conn = connect_db(settings.db_path)
    init_db(conn)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def temp_git_repo(temp_roots: dict[str, Path]) -> Path:
    repo = temp_roots["code_root"] / "alpha-app"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@tessella.local")
    _git(repo, "config", "user.name", "Tessella Test")
    (repo / "README.md").write_text("# Alpha App\n", encoding="utf-8")
    (repo / "src.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    _git(repo, "add", "README.md", "src.py")
    _git(repo, "commit", "-m", "Initial commit")
    return repo


@pytest.fixture
def temp_obsidian_vault(temp_roots: dict[str, Path]) -> Path:
    vault = temp_roots["vault_root"]
    (vault / ".obsidian").mkdir(parents=True, exist_ok=True)
    (vault / ".obsidian" / "workspace.json").write_text("{}", encoding="utf-8")
    (vault / ".trash").mkdir(parents=True, exist_ok=True)
    (vault / ".trash" / "deleted.md").write_text("secret trash", encoding="utf-8")
    (vault / ".secret.md").write_text("hidden dotfile", encoding="utf-8")

    proj_folder = vault / "Projects" / "Alpha"
    proj_folder.mkdir(parents=True, exist_ok=True)
    (proj_folder / "Overview.md").write_text(
        "# Alpha Overview\nLocal companion test project.\n",
        encoding="utf-8",
    )
    (proj_folder / "Decisions.md").write_text(
        "# Decisions\n- Use plain sqlite3.\n",
        encoding="utf-8",
    )
    (proj_folder / "Findings.md").write_text(
        "# Findings\n- Worktrees isolate parallel work.\n",
        encoding="utf-8",
    )
    handoffs = proj_folder / "Handoffs"
    handoffs.mkdir(parents=True, exist_ok=True)
    (handoffs / "2026-10-24-handoff.md").write_text(
        "# Handoff 2026-10-24\nInitial setup done.\n",
        encoding="utf-8",
    )
    (handoffs / "2026-10-25-handoff.md").write_text(
        "# Handoff 2026-10-25\nReady to start M1 worktrees.\n",
        encoding="utf-8",
    )
    (proj_folder / "binary.txt").write_text("not markdown", encoding="utf-8")
    return vault
