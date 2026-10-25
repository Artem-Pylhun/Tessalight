"""Plain sqlite3 repository for operational note records."""

from __future__ import annotations

import hashlib
import sqlite3

from app.models import Note, NoteType, utc_now_iso


class NoteRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def create(
        self,
        *,
        project_id: int,
        title: str,
        note_type: NoteType = NoteType.GENERAL,
        content: str = "",
        obsidian_rel_path: str = "",
        work_item_id: int | None = None,
        source_approval_id: int | None = None,
        sha256: str | None = None,
    ) -> Note:
        now = utc_now_iso()
        digest = (
            sha256
            if sha256 is not None
            else (hashlib.sha256(content.encode("utf-8")).hexdigest() if content else "")
        )
        cur = self._conn.execute(
            """
            INSERT INTO notes (
                project_id, work_item_id, note_type, title,
                obsidian_rel_path, content, sha256, source_approval_id,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                project_id,
                work_item_id,
                str(note_type),
                title,
                obsidian_rel_path,
                content,
                digest,
                source_approval_id,
                now,
                now,
            ),
        )
        note = self.get_by_id(int(cur.lastrowid))
        assert note is not None
        return note

    def get_by_id(self, note_id: int) -> Note | None:
        row = self._conn.execute(
            "SELECT * FROM notes WHERE id = ?",
            (note_id,),
        ).fetchone()
        return Note.from_row(row) if row is not None else None

    def list_by_project(
        self,
        project_id: int,
        *,
        note_type: NoteType | None = None,
    ) -> list[Note]:
        if note_type is not None:
            rows = self._conn.execute(
                "SELECT * FROM notes WHERE project_id = ? AND note_type = ? ORDER BY id DESC",
                (project_id, str(note_type)),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM notes WHERE project_id = ? ORDER BY id DESC",
                (project_id,),
            ).fetchall()
        return [Note.from_row(row) for row in rows]
