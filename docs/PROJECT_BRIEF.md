# Tessella Project Companion — Current Brief

## Status

This is the current product brief. It supersedes all earlier email-assistant plans.

Historical documents in `docs/archive/` describe an earlier Tessella concept with
Paperclip, Gmail triage, Calendar integration, Langfuse, voice input, and app
launching. Do not implement those features in MVP v0.1.

## Product goal

Tessella is a free, local-first personal Project Companion for a solo developer.

It helps the user:

- Choose the project they are working on today.
- Restore project context instantly.
- Continue coding-agent sessions safely.
- Monitor agent progress.
- Ask questions about a project.
- Plan work.
- Collect decisions, findings, and handoffs into Obsidian.
- Work on multiple features or projects in parallel using isolated Git worktrees.

## Primary user loop

1. Select or set the current project.
2. View a deterministic project briefing.
3. Create or select a work item.
4. Start a coding work item in an isolated Git worktree.
5. Continue or resume the coding-agent session.
6. Answer agent questions or ask read-only project questions.
7. Approve or reject proposed notes and tasks.
8. End a session with a handoff note.
9. Inspect local run history and traces.

## MVP v0.1 scope

Build:

- Project registry.
- Current-focus project selection.
- Work-item registry and lifecycle.
- Internal SQLite work queue and run manager.
- Coding-agent adapter interface.
- Hermes CLI adapter.
- Deterministic project briefing.
- Read-only Obsidian integration.
- Git worktree manager.
- Human-controlled merge review.
- Approval queue.
- Local SQLite runs and trace events.
- FastAPI + Jinja2 + HTMX dashboard.
- CLI.

## Explicit MVP exclusions

Do not implement in MVP v0.1:

- Paperclip.
- Gmail.
- Google Calendar.
- Email ingestion or triage.
- Voice input.
- App launching.
- Claude CLI adapter implementation.
- Langfuse Cloud or self-hosted Langfuse.
- PostgreSQL, SQLAlchemy, or Alembic.
- Docker.
- Automatic Git merge, rebase, push, or branch deletion.
- Autonomous multi-agent collaboration.

## Cost and hosting principles

- No recurring cost.
- No paid API keys required for core operation.
- No cloud accounts required for core operation.
- No Docker containers required for MVP v0.1.
- All core data remains local.
- Optional local LLM inference may be added later.

## Agent runtime direction

- Hermes CLI is the first coding-agent runtime.
- Claude CLI is a future runtime.
- Both must plug into the same `CodingAgentAdapter` interface.
- Changing runtime must not require changing Tessella workflows, database schema,
  UI, or MCP tools.

## Safety principles

- Agents propose; deterministic Python validates and executes approved actions.
- No LLM directly writes to Obsidian or performs high-impact mutations.
- All Git commands use `subprocess` with `shell=False` and fixed argument arrays.
- Never automatically run `git merge`, `git rebase`, `git push`, or destructive
  branch deletion.
- Coding work items use isolated Git worktrees and dedicated branches.
- One active coding session per work item.
- One active `WORKSPACE_WRITE` run per work item and per working directory.
- Obsidian access is path-jailed and read-only unless explicitly approved.
- The local UI binds only to `127.0.0.1:8780`.
- Validate `Host` and `Origin` headers and use a `SameSite=Strict` local cookie.

## Document precedence

When documents conflict:

1. `AGENTS.md`
2. `docs/PROJECT_BRIEF.md`
3. `docs/ARCHITECTURE.md`
4. `docs/ROADMAP.md`
5. `docs/DECISIONS.md`
6. Historical documents in `docs/archive/`

Never implement features from historical documents unless the user explicitly asks.