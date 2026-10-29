-- Tessella Project Companion — Idempotent SQLite Schema (M1)

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    slug TEXT NOT NULL UNIQUE,
    alias TEXT UNIQUE,
    repo_path TEXT NOT NULL,
    obsidian_path TEXT NOT NULL DEFAULT '',
    preferred_adapter TEXT NOT NULL DEFAULT 'noop',
    default_branch TEXT NOT NULL DEFAULT 'main',
    test_command TEXT NOT NULL DEFAULT '',
    is_focused INTEGER NOT NULL DEFAULT 0 CHECK (is_focused IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_projects_single_focus
    ON projects (is_focused)
    WHERE is_focused = 1;

CREATE TABLE IF NOT EXISTS work_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    slug TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'feature' CHECK (
        kind IN ('feature', 'bug', 'refactor', 'research', 'docs')
    ),
    status TEXT NOT NULL DEFAULT 'BACKLOG' CHECK (
        status IN (
            'BACKLOG',
            'PLANNING',
            'READY',
            'IN_PROGRESS',
            'BLOCKED_ON_USER',
            'READY_FOR_REVIEW',
            'DONE',
            'ABANDONED'
        )
    ),
    branch_name TEXT,
    worktree_path TEXT,
    pinned_files TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_work_items_project_status
    ON work_items (project_id, status);

CREATE TABLE IF NOT EXISTS work_item_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_item_id INTEGER NOT NULL REFERENCES work_items(id) ON DELETE RESTRICT,
    event_type TEXT NOT NULL CHECK (
        event_type IN (
            'created',
            'status_changed',
            'worktree_assigned',
            'worktree_removed',
            'updated'
        )
    ),
    from_status TEXT,
    to_status TEXT,
    actor TEXT NOT NULL CHECK (actor IN ('human', 'system', 'agent')),
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_work_item_events_item
    ON work_item_events (work_item_id, id);

CREATE TRIGGER IF NOT EXISTS trg_work_item_events_no_update
BEFORE UPDATE ON work_item_events
BEGIN
    SELECT RAISE(ABORT, 'work_item_events is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_work_item_events_no_delete
BEFORE DELETE ON work_item_events
BEGIN
    SELECT RAISE(ABORT, 'work_item_events is append-only');
END;

CREATE TABLE IF NOT EXISTS agent_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    work_item_id INTEGER REFERENCES work_items(id) ON DELETE CASCADE,
    session_kind TEXT NOT NULL CHECK (session_kind IN ('CODING', 'RESEARCH')),
    adapter_name TEXT NOT NULL,
    native_session_id TEXT,
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (
        status IN ('ACTIVE', 'PAUSED', 'ENDED')
    ),
    working_directory TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_one_active_coding
    ON agent_sessions (work_item_id)
    WHERE session_kind = 'CODING' AND status = 'ACTIVE' AND work_item_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    work_item_id INTEGER REFERENCES work_items(id) ON DELETE SET NULL,
    session_id INTEGER REFERENCES agent_sessions(id) ON DELETE SET NULL,
    workflow_type TEXT NOT NULL CHECK (
        workflow_type IN ('brief', 'ask', 'research', 'plan', 'continue', 'handoff')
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
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_runs_project_created
    ON runs (project_id, id DESC);

CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_one_active_write_item
    ON runs (work_item_id)
    WHERE execution_mode = 'WORKSPACE_WRITE' AND status = 'RUNNING' AND work_item_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_one_active_write_dir
    ON runs (working_directory)
    WHERE execution_mode = 'WORKSPACE_WRITE' AND status = 'RUNNING' AND working_directory != '';

CREATE TABLE IF NOT EXISTS trace_events (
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

CREATE INDEX IF NOT EXISTS idx_trace_events_run_seq
    ON trace_events (run_id, seq);

CREATE TABLE IF NOT EXISTS approvals (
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

CREATE INDEX IF NOT EXISTS idx_approvals_project_status
    ON approvals (project_id, status, id DESC);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    work_item_id INTEGER REFERENCES work_items(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'OPEN' CHECK (
        status IN ('OPEN', 'IN_PROGRESS', 'DONE', 'CANCELLED')
    ),
    source_approval_id INTEGER REFERENCES approvals(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_project_status
    ON tasks (project_id, status);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    work_item_id INTEGER REFERENCES work_items(id) ON DELETE SET NULL,
    note_type TEXT NOT NULL DEFAULT 'general' CHECK (
        note_type IN ('overview', 'decision', 'finding', 'handoff', 'general')
    ),
    title TEXT NOT NULL,
    obsidian_rel_path TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    source_approval_id INTEGER REFERENCES approvals(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_notes_project_type
    ON notes (project_id, note_type);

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

CREATE INDEX IF NOT EXISTS idx_pr_comments_work_item
    ON pr_review_comments (work_item_id, id);
