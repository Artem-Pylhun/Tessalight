"""Plain sqlite3 repository for operational note records."""

from __future__ import annotations

import hashlib
import re
import sqlite3

from app.models import Note, NoteType, utc_now_iso

_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}")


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
        note_id = int(cur.lastrowid)
        try:
            self._conn.execute(
                """
                INSERT INTO notes_fts (rowid, title, content, project_id, note_type)
                VALUES (?, ?, ?, ?, ?)
                """,
                (note_id, title, content, project_id, str(note_type)),
            )
        except Exception:
            pass
        note = self.get_by_id(note_id)
        assert note is not None
        return note

    def search_fts(
        self,
        project_id: int,
        query: str,
        *,
        limit: int = 5,
    ) -> list[Note]:
        tokens = _FTS_TOKEN_RE.findall(query or "")
        if not tokens:
            return []
        match_expr = " OR ".join(f'"{t}"' for t in tokens[:12])
        try:
            rows = self._conn.execute(
                """
                SELECT n.*
                FROM notes_fts f
                JOIN notes n ON n.id = f.rowid
                WHERE f.notes_fts MATCH ? AND n.project_id = ?
                ORDER BY bm25(f.notes_fts) ASC, n.id DESC
                LIMIT ?
                """,
                (match_expr, project_id, max(1, int(limit))),
            ).fetchall()
            return [Note.from_row(r) for r in rows]
        except Exception:
            return []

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
