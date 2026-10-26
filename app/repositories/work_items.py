"""Plain sqlite3 repository for work items and append-only work_item_events."""

from __future__ import annotations

import json
import sqlite3

from app.models import (
    ActorType,
    JsonDict,
    WorkItem,
    WorkItemEvent,
    WorkItemEventType,
    WorkItemKind,
    WorkItemStatus,
    utc_now_iso,
)


class WorkItemRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def create(
        self,
        *,
        project_id: int,
        title: str,
        slug: str,
        description: str = "",
        kind: WorkItemKind = WorkItemKind.FEATURE,
        status: WorkItemStatus = WorkItemStatus.BACKLOG,
        branch_name: str | None = None,
        worktree_path: str | None = None,
        pinned_files: list[str] | tuple[str, ...] | None = None,
    ) -> WorkItem:
        now = utc_now_iso()
        import json
        clean_pinned = [str(p).strip() for p in (pinned_files or []) if str(p).strip()]
        cur = self._conn.execute(
            """
            INSERT INTO work_items (
                project_id, title, slug, description, kind, status,
                branch_name, worktree_path, pinned_files, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                project_id,
                title,
                slug,
                description,
                str(kind),
                str(status),
                branch_name,
                worktree_path,
                json.dumps(clean_pinned),
                now,
                now,
            ),
        )
        item = self.get_by_id(int(cur.lastrowid))
        assert item is not None
        return item

    def get_by_id(self, work_item_id: int) -> WorkItem | None:
        row = self._conn.execute(
            "SELECT * FROM work_items WHERE id = ?",
            (work_item_id,),
        ).fetchone()
        return WorkItem.from_row(row) if row is not None else None

    def list_by_project(
        self,
        project_id: int,
        *,
        status: WorkItemStatus | None = None,
    ) -> list[WorkItem]:
        if status is not None:
            rows = self._conn.execute(
                """
                SELECT * FROM work_items
                WHERE project_id = ? AND status = ?
                ORDER BY id DESC
                """,
                (project_id, str(status)),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM work_items WHERE project_id = ? ORDER BY id DESC",
                (project_id,),
            ).fetchall()
        return [WorkItem.from_row(row) for row in rows]

    def update_status(self, work_item_id: int, new_status: WorkItemStatus) -> WorkItem | None:
        now = utc_now_iso()
        cur = self._conn.execute(
            "UPDATE work_items SET status = ?, updated_at = ? WHERE id = ?",
            (str(new_status), now, work_item_id),
        )
        if cur.rowcount == 0:
            return None
        return self.get_by_id(work_item_id)

    def update_worktree(
        self,
        work_item_id: int,
        *,
        branch_name: str | None,
        worktree_path: str | None,
    ) -> WorkItem | None:
        now = utc_now_iso()
        cur = self._conn.execute(
            """
            UPDATE work_items
            SET branch_name = ?, worktree_path = ?, updated_at = ?
            WHERE id = ?
            """,
            (branch_name, worktree_path, now, work_item_id),
        )
        if cur.rowcount == 0:
            return None
        return self.get_by_id(work_item_id)

    def update_pinned_files(
        self,
        work_item_id: int,
        pinned_files: list[str] | tuple[str, ...],
    ) -> WorkItem | None:
        now = utc_now_iso()
        import json
        clean_pinned = [str(p).strip() for p in pinned_files if str(p).strip()]
        cur = self._conn.execute(
            """
            UPDATE work_items
            SET pinned_files = ?, updated_at = ?
            WHERE id = ?
            """,
            (json.dumps(clean_pinned), now, work_item_id),
        )
        if cur.rowcount == 0:
            return None
        return self.get_by_id(work_item_id)

    def append_event(
        self,
        *,
        work_item_id: int,
        event_type: WorkItemEventType,
        actor: ActorType,
        from_status: WorkItemStatus | None = None,
        to_status: WorkItemStatus | None = None,
        detail: JsonDict | None = None,
    ) -> WorkItemEvent:
        now = utc_now_iso()
        detail_json = json.dumps(detail or {}, sort_keys=True)
        cur = self._conn.execute(
            """
            INSERT INTO work_item_events (
                work_item_id, event_type, from_status, to_status,
                actor, detail_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                work_item_id,
                str(event_type),
                str(from_status) if from_status is not None else None,
                str(to_status) if to_status is not None else None,
                str(actor),
                detail_json,
                now,
            ),
        )
        row = self._conn.execute(
            "SELECT * FROM work_item_events WHERE id = ?",
            (int(cur.lastrowid),),
        ).fetchone()
        assert row is not None
        return WorkItemEvent.from_row(row)

    def list_events(self, work_item_id: int) -> list[WorkItemEvent]:
        rows = self._conn.execute(
            "SELECT * FROM work_item_events WHERE work_item_id = ? ORDER BY id ASC",
            (work_item_id,),
        ).fetchall()
        return [WorkItemEvent.from_row(row) for row in rows]
