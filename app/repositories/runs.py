"""Plain sqlite3 repository for runs and ordered trace_events."""

from __future__ import annotations

import sqlite3

from app.db import immediate_transaction
from app.models import (
    ExecutionMode,
    Run,
    RunStatus,
    TraceEvent,
    TraceEventType,
    WorkflowType,
    utc_now_iso,
)


class RunRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def create(
        self,
        *,
        project_id: int,
        workflow_type: WorkflowType,
        execution_mode: ExecutionMode,
        adapter_name: str = "noop",
        model_name: str = "",
        work_item_id: int | None = None,
        task_id: int | None = None,
        session_id: int | None = None,
        working_directory: str = "",
        prompt_text: str = "",
        status: RunStatus = RunStatus.QUEUED,
        attempt: int = 1,
        max_attempts: int = 1,
        idempotency_key: str | None = None,
        lease_owner: str | None = None,
        heartbeat_at: str | None = None,
        run_token_hash: str | None = None,
    ) -> Run:
        now = utc_now_iso()
        started_at = now if status == RunStatus.RUNNING else None
        resolved_heartbeat = heartbeat_at or (now if status == RunStatus.RUNNING else None)
        cur = self._conn.execute(
            """
            INSERT INTO runs (
                project_id, work_item_id, task_id, session_id, workflow_type,
                execution_mode, status, adapter_name, model_name,
                working_directory, prompt_text, attempt, max_attempts,
                idempotency_key, lease_owner, heartbeat_at, run_token_hash,
                started_at, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                project_id,
                work_item_id,
                task_id,
                session_id,
                str(workflow_type),
                str(execution_mode),
                str(status),
                adapter_name,
                model_name,
                working_directory,
                prompt_text,
                max(1, int(attempt)),
                max(1, int(max_attempts)),
                idempotency_key,
                lease_owner,
                resolved_heartbeat,
                run_token_hash,
                started_at,
                now,
            ),
        )
        run = self.get_by_id(int(cur.lastrowid))
        assert run is not None
        return run

    def get_by_idempotency_key(self, project_id: int, idempotency_key: str) -> Run | None:
        row = self._conn.execute(
            "SELECT * FROM runs WHERE project_id = ? AND idempotency_key = ? ORDER BY id DESC LIMIT 1",
            (project_id, idempotency_key),
        ).fetchone()
        return Run.from_row(row) if row is not None else None

    def get_by_id(self, run_id: int) -> Run | None:
        row = self._conn.execute(
            "SELECT * FROM runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        return Run.from_row(row) if row is not None else None

    def list_by_project(self, project_id: int, *, limit: int = 50) -> list[Run]:
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE project_id = ? ORDER BY id DESC LIMIT ?",
            (project_id, limit),
        ).fetchall()
        return [Run.from_row(row) for row in rows]

    def mark_running(self, run_id: int, *, lease_owner: str | None = None) -> Run | None:
        now = utc_now_iso()
        cur = self._conn.execute(
            """
            UPDATE runs
            SET status = 'RUNNING',
                started_at = COALESCE(started_at, ?),
                lease_owner = COALESCE(?, lease_owner),
                heartbeat_at = ?
            WHERE id = ?
              AND status NOT IN ('COMPLETED', 'FAILED', 'CANCELLED')
            """,
            (now, lease_owner, now, run_id),
        )
        if cur.rowcount == 0:
            return self.get_by_id(run_id)
        return self.get_by_id(run_id)

    def update_heartbeat(
        self,
        run_id: int,
        *,
        attempt: int | None = None,
        lease_owner: str | None = None,
        run_token_hash: str | None = None,
    ) -> None:
        now = utc_now_iso()
        self._conn.execute(
            """
            UPDATE runs
            SET heartbeat_at = ?,
                attempt = COALESCE(?, attempt),
                lease_owner = COALESCE(?, lease_owner),
                run_token_hash = COALESCE(?, run_token_hash)
            WHERE id = ?
            """,
            (now, attempt, lease_owner, run_token_hash, run_id),
        )

    def finalize(
        self,
        run_id: int,
        *,
        status: RunStatus,
        summary_text: str = "",
        model_name: str | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        duration_ms: int | None = None,
        error_message: str | None = None,
    ) -> Run | None:
        now = utc_now_iso()
        finished_at = now if status in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED) else None
        clean_model = model_name.strip() if model_name else None
        self._conn.execute(
            """
            UPDATE runs
            SET status = ?,
                summary_text = CASE WHEN ? != '' THEN ? ELSE summary_text END,
                model_name = COALESCE(?, NULLIF(model_name, ''), model_name),
                prompt_tokens = COALESCE(?, prompt_tokens),
                completion_tokens = COALESCE(?, completion_tokens),
                duration_ms = COALESCE(?, duration_ms),
                error_message = COALESCE(?, error_message),
                finished_at = COALESCE(?, finished_at)
            WHERE id = ?
              AND status NOT IN ('COMPLETED', 'FAILED', 'CANCELLED')
            """,
            (
                str(status),
                summary_text,
                summary_text,
                clean_model,
                prompt_tokens,
                completion_tokens,
                duration_ms,
                error_message,
                finished_at,
                run_id,
            ),
        )
        return self.get_by_id(run_id)

    def append_trace_event(
        self,
        *,
        run_id: int,
        event_type: TraceEventType,
        payload_json: str,
        redacted: bool = False,
        truncated: bool = False,
    ) -> TraceEvent:
        now = utc_now_iso()
        with immediate_transaction(self._conn):
            seq_row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM trace_events WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            assert seq_row is not None
            next_seq = int(seq_row["next_seq"])
            cur = self._conn.execute(
                """
                INSERT INTO trace_events (
                    run_id, seq, event_type, payload_json, redacted, truncated, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    next_seq,
                    str(event_type),
                    payload_json,
                    1 if redacted else 0,
                    1 if truncated else 0,
                    now,
                ),
            )
            event_id = int(cur.lastrowid)
        row = self._conn.execute(
            "SELECT * FROM trace_events WHERE id = ?",
            (event_id,),
        ).fetchone()
        assert row is not None
        return TraceEvent.from_row(row)

    def list_trace_events(self, run_id: int) -> list[TraceEvent]:
        rows = self._conn.execute(
            "SELECT * FROM trace_events WHERE run_id = ? ORDER BY seq ASC",
            (run_id,),
        ).fetchall()
        return [TraceEvent.from_row(row) for row in rows]
