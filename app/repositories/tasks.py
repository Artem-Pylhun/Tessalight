"""Plain sqlite3 repository for operational tasks."""

from __future__ import annotations

from collections.abc import Sequence
import json
import sqlite3

from app.models import Task, TaskStatus, utc_now_iso


class TaskRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def create(
        self,
        *,
        project_id: int,
        title: str,
        description: str = "",
        work_item_id: int | None = None,
        status: TaskStatus = TaskStatus.OPEN,
        source_approval_id: int | None = None,
        files_hint: Sequence[str] = (),
        acceptance_criteria: str = "",
        depends_on: Sequence[int] = (),
    ) -> Task:
        now = utc_now_iso()
        cur = self._conn.execute(
            """
            INSERT INTO tasks (
                project_id, work_item_id, title, description,
                status, source_approval_id,
                files_hint_json, acceptance_criteria, depends_on_json,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                project_id,
                work_item_id,
                title,
                description,
                str(status),
                source_approval_id,
                json.dumps([str(f).strip() for f in files_hint if str(f).strip()]),
                acceptance_criteria.strip(),
                json.dumps([int(d) for d in depends_on]),
                now,
                now,
            ),
        )
        task = self.get_by_id(int(cur.lastrowid))
        assert task is not None
        return task

    def get_by_id(self, task_id: int) -> Task | None:
        row = self._conn.execute(
            "SELECT * FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        return Task.from_row(row) if row is not None else None

    def list_by_project(
        self,
        project_id: int,
        *,
        status: TaskStatus | None = None,
        work_item_id: int | None = None,
    ) -> list[Task]:
        query = "SELECT * FROM tasks WHERE project_id = ?"
        params: list[object] = [project_id]
        if status is not None:
            query += " AND status = ?"
            params.append(str(status))
        if work_item_id is not None:
            query += " AND work_item_id = ?"
            params.append(work_item_id)
        query += " ORDER BY id ASC"
        rows = self._conn.execute(query, params).fetchall()
        return [Task.from_row(r) for r in rows]
        return [Task.from_row(row) for row in rows]

    def update_status(self, task_id: int, status: TaskStatus) -> Task | None:
        now = utc_now_iso()
        cur = self._conn.execute(
            "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
            (str(status), now, task_id),
        )
        if cur.rowcount == 0:
            return None
        return self.get_by_id(task_id)
