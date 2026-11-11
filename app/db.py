"""Plain sqlite3 connection management, WAL initialization, and atomic transactions."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import uuid

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def _configure_connection(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA synchronous = NORMAL;")


def connect_db(db_path: Path) -> sqlite3.Connection:
    """Open a configured SQLite connection in explicit-transaction mode."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
    _configure_connection(conn)
    try:
        _repair_broken_fk_references_if_needed(conn)
    except Exception:
        pass
    return conn


def _migrate_approvals_check_constraint_if_needed(conn: sqlite3.Connection) -> None:
    """Idempotently upgrade approvals CHECK constraint to include 'propose_plan'."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'approvals'"
    ).fetchone()
    if row is None or not row["sql"]:
        return
    sql = str(row["sql"])
    if "propose_plan" in sql:
        return

    # Disable foreign keys and auto-FK-rewrite during table recreation per SQLite schema modification rules
    conn.execute("PRAGMA foreign_keys = OFF;")
    conn.execute("PRAGMA legacy_alter_table = ON;")
    try:
        with immediate_transaction(conn):
            conn.execute("ALTER TABLE approvals RENAME TO _approvals_old;")
            conn.execute(
                """
                CREATE TABLE approvals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    work_item_id INTEGER REFERENCES work_items(id) ON DELETE SET NULL,
                    run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
                    proposal_type TEXT NOT NULL CHECK (
                        proposal_type IN (
                            'write_obsidian_note',
                            'append_obsidian_note',
                            'create_task',
                            'create_work_item',
                            'propose_plan'
                        )
                    ),
                    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (
                        status IN ('PENDING', 'APPROVED', 'REJECTED')
                    ),
                    payload_json TEXT NOT NULL,
                    reviewer_note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    decided_at TEXT,
                    executed_at TEXT
                );
                """
            )
            conn.execute(
                """
                INSERT INTO approvals (
                    id, project_id, work_item_id, run_id, proposal_type,
                    status, payload_json, reviewer_note, created_at, decided_at, executed_at
                )
                SELECT
                    id, project_id, work_item_id, run_id, proposal_type,
                    status, payload_json, reviewer_note, created_at, decided_at, executed_at
                FROM _approvals_old;
                """
            )
            conn.execute("DROP TABLE _approvals_old;")
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_approvals_project_status
                    ON approvals (project_id, status, id DESC);
                """
            )
    finally:
        conn.execute("PRAGMA legacy_alter_table = OFF;")
        conn.execute("PRAGMA foreign_keys = ON;")


def _migrate_work_items_pinned_files_if_needed(conn: sqlite3.Connection) -> None:
    """Idempotently add pinned_files column to work_items table if missing."""
    try:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(work_items);").fetchall()]
        if cols and "pinned_files" not in cols:
            conn.execute("ALTER TABLE work_items ADD COLUMN pinned_files TEXT NOT NULL DEFAULT '[]';")
    except Exception:
        pass


def _migrate_projects_auto_approve_notes_if_needed(conn: sqlite3.Connection) -> None:
    """Idempotently add projects.auto_approve_generated_notes (OFF by default)."""
    try:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(projects);").fetchall()]
        if cols and "auto_approve_generated_notes" not in cols:
            conn.execute(
                "ALTER TABLE projects ADD COLUMN auto_approve_generated_notes INTEGER NOT NULL DEFAULT 0;"
            )
    except Exception:
        pass


def _migrate_pr_review_comments_if_needed(conn: sqlite3.Connection) -> None:
    """Idempotently ensure pr_review_comments table exists."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pr_review_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            work_item_id INTEGER NOT NULL REFERENCES work_items(id) ON DELETE CASCADE,
            file_path TEXT NOT NULL,
            line_number INTEGER NOT NULL,
            diff_side TEXT NOT NULL DEFAULT 'new' CHECK (diff_side IN ('old', 'new', 'context')),
            comment_text TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            resolved INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(pr_review_comments);").fetchall()]
    if "resolved" not in cols:
        conn.execute("ALTER TABLE pr_review_comments ADD COLUMN resolved INTEGER NOT NULL DEFAULT 0;")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_pr_comments_work_item
            ON pr_review_comments (work_item_id, id);
        """
    )


def _migrate_p0_to_p5_schema_if_needed(conn: sqlite3.Connection) -> None:
    """Idempotently add P0–P5 columns, tables, and expanded workflow_type CHECK constraints."""
    try:
        sess_cols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_sessions);").fetchall()}
        if sess_cols and "rolling_summary" not in sess_cols:
            conn.execute("ALTER TABLE agent_sessions ADD COLUMN rolling_summary TEXT NOT NULL DEFAULT '';")
    except Exception:
        pass

    try:
        task_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks);").fetchall()}
        if task_cols:
            if "files_hint_json" not in task_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN files_hint_json TEXT NOT NULL DEFAULT '[]';")
            if "acceptance_criteria" not in task_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN acceptance_criteria TEXT NOT NULL DEFAULT '';")
            if "depends_on_json" not in task_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN depends_on_json TEXT NOT NULL DEFAULT '[]';")
    except Exception:
        pass

    try:
        run_cols = {r["name"] for r in conn.execute("PRAGMA table_info(runs);").fetchall()}
        if run_cols:
            if "task_id" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL;")
            if "attempt" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1;")
            if "max_attempts" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN max_attempts INTEGER NOT NULL DEFAULT 1;")
            if "idempotency_key" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN idempotency_key TEXT;")
            if "lease_owner" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN lease_owner TEXT;")
            if "heartbeat_at" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN heartbeat_at TEXT;")
            if "run_token_hash" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN run_token_hash TEXT;")
    except Exception:
        pass

    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'runs'"
    ).fetchone()
    if row is not None and row["sql"] and "'replan'" not in str(row["sql"]):
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.execute("PRAGMA legacy_alter_table = ON;")
        try:
            with immediate_transaction(conn):
                conn.execute("ALTER TABLE runs RENAME TO _runs_old;")
                conn.execute(
                    """
                    CREATE TABLE runs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                        work_item_id INTEGER REFERENCES work_items(id) ON DELETE SET NULL,
                        task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
                        session_id INTEGER REFERENCES agent_sessions(id) ON DELETE SET NULL,
                        workflow_type TEXT NOT NULL CHECK (
                            workflow_type IN ('brief', 'ask', 'research', 'plan', 'continue', 'handoff', 'replan', 'review')
                        ),
                        execution_mode TEXT NOT NULL CHECK (
                            execution_mode IN ('DETERMINISTIC', 'READ_ONLY', 'WORKSPACE_WRITE')
                        ),
                        status TEXT NOT NULL DEFAULT 'QUEUED' CHECK (
                            status IN ('QUEUED', 'RUNNING', 'PAUSED_ON_USER', 'COMPLETED', 'FAILED', 'CANCELLED')
                        ),
                        adapter_name TEXT NOT NULL DEFAULT 'noop',
                        model_name TEXT NOT NULL DEFAULT '',
                        working_directory TEXT NOT NULL DEFAULT '',
                        prompt_text TEXT NOT NULL DEFAULT '',
                        summary_text TEXT NOT NULL DEFAULT '',
                        prompt_tokens INTEGER,
                        completion_tokens INTEGER,
                        duration_ms INTEGER,
                        error_message TEXT,
                        attempt INTEGER NOT NULL DEFAULT 1,
                        max_attempts INTEGER NOT NULL DEFAULT 1,
                        idempotency_key TEXT,
                        lease_owner TEXT,
                        heartbeat_at TEXT,
                        run_token_hash TEXT,
                        started_at TEXT,
                        finished_at TEXT,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    INSERT INTO runs (
                        id, project_id, work_item_id, task_id, session_id, workflow_type,
                        execution_mode, status, adapter_name, model_name,
                        working_directory, prompt_text, summary_text,
                        prompt_tokens, completion_tokens, duration_ms, error_message,
                        attempt, max_attempts, idempotency_key, lease_owner,
                        heartbeat_at, run_token_hash, started_at, finished_at, created_at
                    )
                    SELECT
                        id, project_id, work_item_id, task_id, session_id, workflow_type,
                        execution_mode, status, adapter_name, model_name,
                        working_directory, prompt_text, summary_text,
                        prompt_tokens, completion_tokens, duration_ms, error_message,
                        COALESCE(attempt, 1), COALESCE(max_attempts, 1), idempotency_key,
                        lease_owner, heartbeat_at, run_token_hash, started_at, finished_at, created_at
                    FROM _runs_old;
                    """
                )
                conn.execute("DROP TABLE _runs_old;")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_runs_project_created ON runs (project_id, id DESC);"
                )
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_one_active_write_item
                        ON runs (work_item_id)
                        WHERE execution_mode = 'WORKSPACE_WRITE' AND status = 'RUNNING' AND work_item_id IS NOT NULL;
                    """
                )
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_one_active_write_dir
                        ON runs (working_directory)
                        WHERE execution_mode = 'WORKSPACE_WRITE' AND status = 'RUNNING' AND working_directory != '';
                    """
                )
        finally:
            conn.execute("PRAGMA legacy_alter_table = OFF;")
            conn.execute("PRAGMA foreign_keys = ON;")


def _repair_broken_fk_references_if_needed(conn: sqlite3.Connection) -> None:
    """Repair any child tables whose FK references were rewritten to _runs_old or _approvals_old."""
    broken_rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND (sql LIKE '%_runs_old%' OR sql LIKE '%_approvals_old%')"
    ).fetchall()
    if not broken_rows:
        return

    broken_names = {str(r["name"]) for r in broken_rows}
    conn.execute("PRAGMA foreign_keys = OFF;")
    conn.execute("PRAGMA legacy_alter_table = ON;")
    try:
        with immediate_transaction(conn):
            if "trace_events" in broken_names:
                conn.execute("ALTER TABLE trace_events RENAME TO _trace_events_fix;")
                conn.execute(
                    """
                    CREATE TABLE trace_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                        seq INTEGER NOT NULL,
                        event_type TEXT NOT NULL CHECK (
                            event_type IN (
                                'context_pack',
                                'assistant_text',
                                'tool_call',
                                'tool_result',
                                'question',
                                'proposal',
                                'guardrail',
                                'error'
                            )
                        ),
                        payload_json TEXT NOT NULL,
                        redacted INTEGER NOT NULL DEFAULT 0 CHECK (redacted IN (0, 1)),
                        truncated INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
                        created_at TEXT NOT NULL,
                        UNIQUE (run_id, seq)
                    );
                    """
                )
                conn.execute(
                    """
                    INSERT INTO trace_events (id, run_id, seq, event_type, payload_json, redacted, truncated, created_at)
                    SELECT id, run_id, seq, event_type, payload_json, redacted, truncated, created_at
                    FROM _trace_events_fix;
                    """
                )
                conn.execute("DROP TABLE _trace_events_fix;")

            if "approvals" in broken_names:
                conn.execute("ALTER TABLE approvals RENAME TO _approvals_fix;")
                conn.execute(
                    """
                    CREATE TABLE approvals (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                        work_item_id INTEGER REFERENCES work_items(id) ON DELETE SET NULL,
                        run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
                        proposal_type TEXT NOT NULL CHECK (
                            proposal_type IN (
                                'write_obsidian_note',
                                'append_obsidian_note',
                                'create_task',
                                'create_work_item',
                                'propose_plan'
                            )
                        ),
                        status TEXT NOT NULL DEFAULT 'PENDING' CHECK (
                            status IN ('PENDING', 'APPROVED', 'REJECTED')
                        ),
                        payload_json TEXT NOT NULL,
                        reviewer_note TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        decided_at TEXT,
                        executed_at TEXT
                    );
                    """
                )
                conn.execute(
                    """
                    INSERT INTO approvals (
                        id, project_id, work_item_id, run_id, proposal_type,
                        status, payload_json, reviewer_note, created_at, decided_at, executed_at
                    )
                    SELECT
                        id, project_id, work_item_id, run_id, proposal_type,
                        status, payload_json, reviewer_note, created_at, decided_at, executed_at
                    FROM _approvals_fix;
                    """
                )
                conn.execute("DROP TABLE _approvals_fix;")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_approvals_project_status ON approvals (project_id, status, id DESC);"
                )

            if "spans" in broken_names:
                conn.execute("ALTER TABLE spans RENAME TO _spans_fix;")
                conn.execute(
                    """
                    CREATE TABLE spans (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        trace_id TEXT NOT NULL,
                        span_id TEXT NOT NULL UNIQUE,
                        parent_span_id TEXT,
                        run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                        work_item_id INTEGER REFERENCES work_items(id) ON DELETE SET NULL,
                        name TEXT NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'INTERNAL'
                            CHECK (kind IN ('INTERNAL', 'CLIENT', 'SERVER')),
                        status_code TEXT NOT NULL DEFAULT 'OK'
                            CHECK (status_code IN ('UNSET', 'OK', 'ERROR')),
                        start_time_unix_nano INTEGER NOT NULL,
                        end_time_unix_nano INTEGER,
                        duration_ms INTEGER,
                        attributes_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    INSERT INTO spans (
                        id, trace_id, span_id, parent_span_id, run_id, work_item_id,
                        name, kind, status_code, start_time_unix_nano,
                        end_time_unix_nano, duration_ms, attributes_json, created_at
                    )
                    SELECT
                        id, trace_id, span_id, parent_span_id, run_id, work_item_id,
                        name, kind, status_code, start_time_unix_nano,
                        end_time_unix_nano, duration_ms, attributes_json, created_at
                    FROM _spans_fix;
                    """
                )
                conn.execute("DROP TABLE _spans_fix;")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_spans_run ON spans (run_id, id ASC);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_spans_trace ON spans (trace_id, id ASC);")

            if "handoff_packets" in broken_names:
                conn.execute("ALTER TABLE handoff_packets RENAME TO _handoff_packets_fix;")
                conn.execute(
                    """
                    CREATE TABLE handoff_packets (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                        work_item_id INTEGER REFERENCES work_items(id) ON DELETE SET NULL,
                        run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
                        from_role TEXT NOT NULL,
                        to_role TEXT NOT NULL,
                        from_adapter TEXT NOT NULL,
                        to_adapter TEXT NOT NULL,
                        summary TEXT NOT NULL,
                        open_questions_json TEXT NOT NULL DEFAULT '[]',
                        artifacts_json TEXT NOT NULL DEFAULT '[]',
                        source_approval_id INTEGER REFERENCES approvals(id) ON DELETE SET NULL,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    INSERT INTO handoff_packets (
                        id, project_id, work_item_id, run_id, from_role, to_role,
                        from_adapter, to_adapter, summary, open_questions_json,
                        artifacts_json, source_approval_id, created_at
                    )
                    SELECT
                        id, project_id, work_item_id, run_id, from_role, to_role,
                        from_adapter, to_adapter, summary, open_questions_json,
                        artifacts_json, source_approval_id, created_at
                    FROM _handoff_packets_fix;
                    """
                )
                conn.execute("DROP TABLE _handoff_packets_fix;")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_handoff_packets_work_item ON handoff_packets (work_item_id, id DESC);"
                )

            # Also unstick any RUNNING runs that crashed with 0 trace_events while FKs were broken
            conn.execute(
                """
                UPDATE runs
                SET status = 'FAILED',
                    error_message = 'Recovered from broken FK schema reference (_runs_old); please trigger the run again.',
                    finished_at = COALESCE(finished_at, heartbeat_at, started_at, created_at)
                WHERE status = 'RUNNING'
                  AND NOT EXISTS (SELECT 1 FROM trace_events WHERE trace_events.run_id = runs.id);
                """
            )
    finally:
        conn.execute("PRAGMA legacy_alter_table = OFF;")
        conn.execute("PRAGMA foreign_keys = ON;")


def init_db(target: Path | sqlite3.Connection) -> None:
    """Apply idempotent schema.sql to a database path or open connection."""
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    if isinstance(target, Path):
        conn = connect_db(target)
        try:
            conn.executescript(schema_sql)
            _migrate_approvals_check_constraint_if_needed(conn)
            _migrate_work_items_pinned_files_if_needed(conn)
            _migrate_projects_auto_approve_notes_if_needed(conn)
            _migrate_pr_review_comments_if_needed(conn)
            _migrate_p0_to_p5_schema_if_needed(conn)
            _repair_broken_fk_references_if_needed(conn)
            _configure_connection(conn)
        finally:
            conn.close()
    else:
        target.executescript(schema_sql)
        _migrate_approvals_check_constraint_if_needed(target)
        _migrate_work_items_pinned_files_if_needed(target)
        _migrate_projects_auto_approve_notes_if_needed(target)
        _migrate_pr_review_comments_if_needed(target)
        _migrate_p0_to_p5_schema_if_needed(target)
        _repair_broken_fk_references_if_needed(target)
        _configure_connection(target)


@contextmanager
def immediate_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Execute an atomic SQLite transaction (BEGIN IMMEDIATE or nested SAVEPOINT)."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            yield conn
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        else:
            if conn.in_transaction:
                conn.execute("COMMIT;")
    else:
        savepoint = f"sp_{uuid.uuid4().hex}"
        conn.execute(f"SAVEPOINT {savepoint};")
        try:
            yield conn
        except BaseException:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint};")
            conn.execute(f"RELEASE SAVEPOINT {savepoint};")
            raise
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint};")
