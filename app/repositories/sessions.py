"""Plain sqlite3 repository for agent sessions."""

from __future__ import annotations

import sqlite3

from app.models import AgentSession, SessionKind, SessionStatus, utc_now_iso


class SessionRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def create(
        self,
        *,
        project_id: int,
        session_kind: SessionKind,
        adapter_name: str,
        work_item_id: int | None = None,
        native_session_id: str | None = None,
        status: SessionStatus = SessionStatus.ACTIVE,
        working_directory: str = "",
    ) -> AgentSession:
        now = utc_now_iso()
        cur = self._conn.execute(
            """
            INSERT INTO agent_sessions (
                project_id, work_item_id, session_kind, adapter_name,
                native_session_id, status, working_directory,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                project_id,
                work_item_id,
                str(session_kind),
                adapter_name,
                native_session_id,
                str(status),
                working_directory,
                now,
                now,
            ),
        )
        session = self.get_by_id(int(cur.lastrowid))
        assert session is not None
        return session

    def get_by_id(self, session_id: int) -> AgentSession | None:
        row = self._conn.execute(
            "SELECT * FROM agent_sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        return AgentSession.from_row(row) if row is not None else None

    def get_active_coding_for_work_item(self, work_item_id: int) -> AgentSession | None:
        row = self._conn.execute(
            """
            SELECT * FROM agent_sessions
            WHERE work_item_id = ? AND session_kind = 'CODING' AND status = 'ACTIVE'
            LIMIT 1
            """,
            (work_item_id,),
        ).fetchone()
        return AgentSession.from_row(row) if row is not None else None

    def list_by_project(self, project_id: int) -> list[AgentSession]:
        rows = self._conn.execute(
            "SELECT * FROM agent_sessions WHERE project_id = ? ORDER BY id DESC",
            (project_id,),
        ).fetchall()
        return [AgentSession.from_row(row) for row in rows]

    def update_status(
        self,
        session_id: int,
        status: SessionStatus,
        *,
        native_session_id: str | None = None,
    ) -> AgentSession | None:
        now = utc_now_iso()
        if native_session_id is not None:
            cur = self._conn.execute(
                """
                UPDATE agent_sessions
                SET status = ?, native_session_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (str(status), native_session_id, now, session_id),
            )
        else:
            cur = self._conn.execute(
                "UPDATE agent_sessions SET status = ?, updated_at = ? WHERE id = ?",
                (str(status), now, session_id),
            )
        if cur.rowcount == 0:
            return None
        return self.get_by_id(session_id)
