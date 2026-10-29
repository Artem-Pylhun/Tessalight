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

    # Disable foreign keys during table recreation per SQLite schema modification rules
    conn.execute("PRAGMA foreign_keys = OFF;")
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
        conn.execute("PRAGMA foreign_keys = ON;")


def _migrate_work_items_pinned_files_if_needed(conn: sqlite3.Connection) -> None:
    """Idempotently add pinned_files column to work_items table if missing."""
    try:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(work_items);").fetchall()]
        if cols and "pinned_files" not in cols:
            conn.execute("ALTER TABLE work_items ADD COLUMN pinned_files TEXT NOT NULL DEFAULT '[]';")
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
            updated_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_pr_comments_work_item
            ON pr_review_comments (work_item_id, id);
        """
    )


def init_db(target: Path | sqlite3.Connection) -> None:
    """Apply idempotent schema.sql to a database path or open connection."""
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    if isinstance(target, Path):
        conn = connect_db(target)
        try:
            conn.executescript(schema_sql)
            _migrate_approvals_check_constraint_if_needed(conn)
            _migrate_work_items_pinned_files_if_needed(conn)
            _migrate_pr_review_comments_if_needed(conn)
            _configure_connection(conn)
        finally:
            conn.close()
    else:
        target.executescript(schema_sql)
        _migrate_approvals_check_constraint_if_needed(target)
        _migrate_work_items_pinned_files_if_needed(target)
        _migrate_pr_review_comments_if_needed(target)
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
