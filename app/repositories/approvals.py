"""Plain sqlite3 repository for approval proposals and atomic state transitions."""

from __future__ import annotations

import sqlite3

from app.models import Approval, ApprovalStatus, ProposalType, utc_now_iso


class ApprovalRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def create(
        self,
        *,
        project_id: int,
        proposal_type: ProposalType,
        payload_json: str,
        work_item_id: int | None = None,
        run_id: int | None = None,
    ) -> Approval:
        now = utc_now_iso()
        cur = self._conn.execute(
            """
            INSERT INTO approvals (
                project_id, work_item_id, run_id, proposal_type,
                status, payload_json, created_at
            )
            VALUES (?, ?, ?, ?, 'PENDING', ?, ?)
            """,
            (
                project_id,
                work_item_id,
                run_id,
                str(proposal_type),
                payload_json,
                now,
            ),
        )
        approval = self.get_by_id(int(cur.lastrowid))
        assert approval is not None
        return approval

    def get_by_id(self, approval_id: int) -> Approval | None:
        row = self._conn.execute(
            "SELECT * FROM approvals WHERE id = ?",
            (approval_id,),
        ).fetchone()
        return Approval.from_row(row) if row is not None else None

    def list_by_project(
        self,
        project_id: int,
        *,
        status: ApprovalStatus | None = None,
    ) -> list[Approval]:
        if status is not None:
            rows = self._conn.execute(
                "SELECT * FROM approvals WHERE project_id = ? AND status = ? ORDER BY id DESC",
                (project_id, str(status)),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM approvals WHERE project_id = ? ORDER BY id DESC",
                (project_id,),
            ).fetchall()
        return [Approval.from_row(row) for row in rows]

    def transition_from_pending(
        self,
        approval_id: int,
        *,
        new_status: ApprovalStatus,
        reviewer_note: str = "",
        mark_executed: bool = False,
    ) -> bool:
        """Atomically transition a PENDING approval; returns True iff this call claimed it."""
        if new_status == ApprovalStatus.PENDING:
            raise ValueError("Cannot transition approval back to PENDING.")
        now = utc_now_iso()
        executed_at = now if mark_executed else None
        cur = self._conn.execute(
            """
            UPDATE approvals
            SET status = ?,
                reviewer_note = ?,
                decided_at = ?,
                executed_at = ?
            WHERE id = ? AND status = 'PENDING'
            """,
            (str(new_status), reviewer_note, now, executed_at, approval_id),
        )
        return cur.rowcount == 1
