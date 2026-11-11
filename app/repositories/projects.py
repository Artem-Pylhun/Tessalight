"""Plain sqlite3 repository for projects and focus state."""

from __future__ import annotations

import sqlite3

from app.db import immediate_transaction
from app.models import Project, utc_now_iso


class ProjectRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def create(
        self,
        *,
        name: str,
        slug: str,
        repo_path: str,
        alias: str | None = None,
        obsidian_path: str = "",
        preferred_adapter: str = "noop",
        default_branch: str = "main",
        test_command: str = "",
        is_focused: bool = False,
    ) -> Project:
        now = utc_now_iso()
        with immediate_transaction(self._conn):
            if is_focused:
                self._conn.execute(
                    "UPDATE projects SET is_focused = 0, updated_at = ? WHERE is_focused = 1",
                    (now,),
                )
            cur = self._conn.execute(
                """
                INSERT INTO projects (
                    name, slug, alias, repo_path, obsidian_path,
                    preferred_adapter, default_branch, test_command,
                    is_focused, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    slug,
                    alias,
                    repo_path,
                    obsidian_path,
                    preferred_adapter,
                    default_branch,
                    test_command,
                    1 if is_focused else 0,
                    now,
                    now,
                ),
            )
            project_id = int(cur.lastrowid)
        project = self.get_by_id(project_id)
        assert project is not None
        return project

    def get_by_id(self, project_id: int) -> Project | None:
        row = self._conn.execute(
            "SELECT * FROM projects WHERE id = ?",
            (project_id,),
        ).fetchone()
        return Project.from_row(row) if row is not None else None

    def get_by_identifier(self, identifier: str | int) -> Project | None:
        """Lookup project by numeric ID, slug, alias, or exact name."""
        if isinstance(identifier, int) or (
            isinstance(identifier, str) and identifier.isdigit()
        ):
            by_id = self.get_by_id(int(identifier))
            if by_id is not None:
                return by_id
        text = str(identifier).strip()
        row = self._conn.execute(
            """
            SELECT * FROM projects
            WHERE slug = ? OR alias = ? OR name = ?
            LIMIT 1
            """,
            (text, text, text),
        ).fetchone()
        return Project.from_row(row) if row is not None else None

    def get_focused(self) -> Project | None:
        row = self._conn.execute(
            "SELECT * FROM projects WHERE is_focused = 1 LIMIT 1"
        ).fetchone()
        return Project.from_row(row) if row is not None else None

    def list_all(self) -> list[Project]:
        rows = self._conn.execute(
            "SELECT * FROM projects ORDER BY is_focused DESC, name ASC, id ASC"
        ).fetchall()
        return [Project.from_row(row) for row in rows]

    def set_focus(self, project_id: int) -> Project | None:
        now = utc_now_iso()
        with immediate_transaction(self._conn):
            exists = self._conn.execute(
                "SELECT 1 FROM projects WHERE id = ?",
                (project_id,),
            ).fetchone()
            if exists is None:
                return None
            self._conn.execute(
                "UPDATE projects SET is_focused = 0, updated_at = ? WHERE is_focused = 1",
                (now,),
            )
            self._conn.execute(
                "UPDATE projects SET is_focused = 1, updated_at = ? WHERE id = ?",
                (now, project_id),
            )
        return self.get_by_id(project_id)

    def update_preferences(
        self,
        project_id: int,
        *,
        preferred_adapter: str | None = None,
        obsidian_path: str | None = None,
        default_branch: str | None = None,
        test_command: str | None = None,
        auto_approve_generated_notes: bool | None = None,
    ) -> Project | None:
        existing = self.get_by_id(project_id)
        if existing is None:
            return None
        now = utc_now_iso()
        new_adapter = preferred_adapter if preferred_adapter is not None else existing.preferred_adapter
        new_obs = obsidian_path if obsidian_path is not None else existing.obsidian_path
        new_branch = default_branch if default_branch is not None else existing.default_branch
        new_test = test_command if test_command is not None else existing.test_command
        new_auto = (
            existing.auto_approve_generated_notes
            if auto_approve_generated_notes is None
            else bool(auto_approve_generated_notes)
        )
        with immediate_transaction(self._conn):
            self._conn.execute(
                """
                UPDATE projects
                SET preferred_adapter = ?,
                    obsidian_path = ?,
                    default_branch = ?,
                    test_command = ?,
                    auto_approve_generated_notes = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (new_adapter, new_obs, new_branch, new_test, 1 if new_auto else 0, now, project_id),
            )
        return self.get_by_id(project_id)
