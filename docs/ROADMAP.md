# Tessella MVP v0.1 Roadmap

## M1 — Local foundation, project continuity, worktrees (Status: Implemented — 2026-10-25)

### M1 scope

Build:

1. Python 3.12 uv project.
2. Plain SQLite database with WAL mode and one idempotent `schema.sql`.
3. Tables:
   - projects
   - work_items
   - work_item_events
   - agent_sessions
   - runs
   - trace_events
   - tasks
   - notes
   - approvals
4. Project registry with `$CODE_ROOT` and `$VAULT_ROOT` expansion.
5. Current-focus project selection.
6. Work-item CRUD and lifecycle state machine.
7. Append-only work-item event log.
8. Approval service with atomic transitions and idempotency.
9. `CodingAgentAdapter` interface and `NoopAgentAdapter`.
10. FastAPI + Jinja2 + HTMX dashboard on `127.0.0.1:8780`.
11. Localhost Host/Origin/cookie protection.
12. CLI.
13. Deterministic Git inspection.
14. Read-only path-jailed Obsidian briefing reader.
15. Git worktree manager.
16. Pytest suite.

### M1 acceptance criteria

1. App starts locally with no paid API, cloud account, Docker container, or
   Paperclip dependency.
2. User can register projects and set a current-focus project.
3. User can create and transition work items.
4. Invalid work-item transitions are rejected.
5. Every work-item transition creates an append-only event.
6. Approvals transition atomically and cannot be executed twice.
7. Project briefing shows Git state, tasks, and Obsidian context.
8. Obsidian reader blocks path escapes and non-Markdown access.
9. Coding work items create isolated Git worktrees and branches.
10. Tessella never automatically merges, rebases, pushes, or deletes branches.
11. Cross-origin requests are rejected.
12. Tests pass.

## M2 — Approval gate, MCP servers, Obsidian proposals (Status: Implemented — 2026-10-25)

### M2 scope

Build:

1. Read-only path-jailed `obsidian-mcp`.
2. `companion-mcp` with:
   - `ask_user`
   - `propose_task`
   - `propose_obsidian_note`
   - `propose_plan`
   - `propose_work_item`
3. Diff-preview approval UI.
4. SHA-256 optimistic locking for Obsidian writes.
5. Atomic approved note and task writes.

### M2 acceptance criteria

- MCP tools cannot directly mutate Obsidian or tasks.
- Path escapes are rejected.
- Concurrent Obsidian edits produce a conflict warning.
- Approved proposals create tasks or notes exactly once.

## M3 — Hermes adapter, local runs, read-only research (Status: Implemented — 2026-10-25)

### M3 scope

Build:

1. Hermes CLI adapter.
2. Optional local Ollama/OpenAI-compatible inference configuration.
3. Internal work-queue worker.
4. Concurrency semaphore.
5. Restart recovery for interrupted runs.
6. Live SSE progress streaming.
7. Read-only Ask/Research/Plan workflows.
8. Local trace inspector.

### M3 acceptance criteria

- A read-only question can be answered using repository and Obsidian context.
- Read-only mode cannot modify repository files.
- Multiple read-only runs can be queued and monitored.
- A cancelled or failed run is visible in local trace history.

## M4 — Coding sessions, resume, questions, plans (Status: Implemented — 2026-10-25)

### M4 scope

Build:

1. Worktree-bound `WORKSPACE_WRITE` coding sessions with primary repo default_branch protection and isolated working_directory verification.
2. Hermes session resume with `native_session_id` persistence across multi-turn `continue` runs.
3. Compact context-pack injection (`ContextPacker`) combining work-item goals, Git diff/status, open tasks, and path-jailed Obsidian notes with untrusted boundary framing and secret redaction.
4. Agent question flow pausing runs as `PAUSED_ON_USER`, pausing sessions cleanly, and moving work items to `BLOCKED_ON_USER` with append-only event logging.
5. Human answer/resume flow (`submit_answer_and_resume`) restoring work items to `IN_PROGRESS` and resuming runs on the exact same session record.
6. Plan approval flow for `propose_plan` proposals with numbered step inspection in the UI.
7. Approved plan-to-task conversion creating ordered SQLite `tasks` atomically with `source_approval_id` idempotency.

### M4 acceptance criteria

1. A coding work item can be continued across multiple turns on the same session.
2. Agent questions pause the run and wait for user input.
3. Answering a question resumes the same session and native adapter ID.
4. Approved plans create tasks atomically in SQLite with idempotency guarantee.
5. No second active coding run or session can target the same work item or worktree.
6. Context pack deterministically injects work item goals, Git status/diffs, open tasks, and path-jailed Obsidian notes with untrusted boundary framing.

## M5 — Handoffs, multi-PC portability, regression suite (Status: Implemented — 2026-10-25)

### M5 scope

Build:

1. End-session handoff workflow (`HandoffService` + UI + CLI).
2. Handoff, findings, and decisions reviewable approval proposals.
3. Approved atomic, path-jailed Obsidian handoff writing (`ObsidianVaultWriter`).
4. Context restoration on restart picking up latest timestamped handoffs (`ContextPacker` + `BriefingService`).
5. Portable project configuration using `$CODE_ROOT` and `$VAULT_ROOT` environment roots.
6. Manifest export/import CLI (`tessella project export / import`) for bootstrapping second PCs.
7. Graceful non-portable path and broken worktree diagnostics in `doctor` and `BriefingService`.
8. Full MVP v0.1 regression test suite covering all 8 safety invariants.

### M5 acceptance criteria

1. Ending a session produces a reviewable handoff proposal without writing directly to Obsidian.
2. Approved handoff notes are written safely and atomically to Obsidian with SHA-256 concurrency checks.
3. Restarting Tessella restores full project context and highlights the latest handoff.
4. A project can be synchronized to another PC with different directory layouts by syncing Git/Obsidian and importing portable manifests.
5. `doctor` and `BriefingService` diagnose machine-specific paths and broken worktrees gracefully with actionable warnings.
6. Comprehensive regression test suite passes.

---

## MVP v0.1 Status: Complete (Milestones M1–M5 Implemented & Verified)
All core capabilities of Tessella MVP v0.1 are implemented, tested, and passing static quality checks with zero cloud, Docker, paid API, or external package dependencies.
