# Tessella Project Companion — Architecture v0.1

## System summary

Tessella is a local Python application that coordinates coding-agent work across
projects and isolated Git worktrees.

It consists of:

1. A local FastAPI + HTMX dashboard.
2. A SQLite-backed project, work-item, run, task, note, approval, and trace store.
3. An internal work-queue orchestrator.
4. A pluggable coding-agent adapter layer.
5. Read-only Obsidian integration.
6. Safe Git worktree management.
7. A human approval gate.

## Architecture diagram

```mermaid
flowchart TB
    User[User] --> UI[Local Web UI / CLI]

    UI --> Orch[Internal Orchestrator]
    Orch --> DB[(SQLite)]
    Orch --> Packer[Context Packer]
    Orch --> Adapter[CodingAgentAdapter]

    Packer --> Git[Local Git Repository]
    Packer --> Obsidian[Obsidian Vault]
    Packer --> DB

    Adapter --> Hermes[Hermes CLI Adapter]
    Adapter -.-> Claude[Claude CLI Adapter - Future]

    Hermes --> Worktree[Git Worktree]
    Hermes --> MCP[Local MCP Tools]
    Claude -.-> MCP

    MCP --> Companion[companion-mcp]
    MCP --> ObsRead[obsidian-mcp read-only]

    Companion --> Approvals[Approval Queue]
    ObsRead --> Obsidian

    Orch --> Trace[Local Trace Store]
    UI --> Approvals
```

## Core components

### Project registry

Stores projects, aliases, repository paths, Obsidian folders, preferred adapter,
default branch, test command, and current-focus state.

### Work items

A work item is the canonical unit of work: a feature, bug, refactor, research
question, or documentation task.

Lifecycle:

```text
BACKLOG
→ PLANNING
→ READY
→ IN_PROGRESS
→ BLOCKED_ON_USER
→ READY_FOR_REVIEW
→ DONE
```

Alternative terminal state:

```text
ABANDONED
```

Only a human may move a work item from `READY_FOR_REVIEW` to `DONE`.

### Agent sessions

A session represents a resumable conversation with a coding-agent runtime.

Rules:

- One active `CODING` session per work item.
- Read-only research sessions may run independently.
- A session stores the runtime adapter and native resume identifier.

### Runs

A run is one workflow execution or agent turn.

Workflow types:

- `brief`
- `ask`
- `research`
- `plan`
- `continue`
- `handoff`

Execution modes:

- `DETERMINISTIC`
- `READ_ONLY`
- `WORKSPACE_WRITE`

### Trace events

Every run records an ordered local trace:

- Context pack.
- Assistant text.
- Tool calls and results.
- Questions.
- Proposals.
- Guardrail events.
- Errors.

Trace payloads are redacted and size-capped.

### Approval gate

Agents cannot directly write to Obsidian or create tasks.

They may only propose:

- `write_obsidian_note`
- `append_obsidian_note`
- `create_task`
- `create_work_item`

The user reviews, edits, approves, or rejects each proposal.

Approved Obsidian writes use:

- Path validation.
- Markdown-only restriction.
- SHA-256 optimistic concurrency check.
- Atomic temporary-file rename.

## Git worktree rules

- The primary repository checkout remains on its default branch.
- Each coding work item receives its own Git worktree.
- Each work item receives a dedicated branch:
  `wi/<work_item_id>-<slug>`.
- Tessella creates and tracks worktrees.
- Agent CLIs operate inside the assigned worktree.
- Tessella never automatically merges, rebases, pushes, or deletes branches.
- Merge conflict previews are read-only.
- The human merges branches manually.
- Worktree cleanup requires confirmation that the branch is merged and the
  worktree is clean, or explicit user approval to discard changes.

## Parallelism rules

- Multiple read-only research sessions may run in parallel.
- Multiple coding work items may run in parallel only when each has a distinct
  Git worktree and branch.
- A local LLM concurrency semaphore may limit simultaneous model runs.
- Excess runs remain queued and cancellable.

## Security model

Treat repository files and Obsidian notes as untrusted content.

Defenses:

- Separate system instructions from untrusted content.
- Use structured proposals and schema validation.
- Restrict tools by workflow and adapter.
- Require approval for durable writes.
- Use path jails for Obsidian access.
- Block `.obsidian/`, `.git/`, `.trash/`, dotfiles, and non-Markdown files.
- Redact likely secrets from traces and proposals.
- Bind UI to localhost.
- Validate `Host` and `Origin`.
- Use `SameSite=Strict` local authentication cookie.

## Observability

Use local SQLite tables:

- `runs`
- `trace_events`

Capture:

- Run status.
- Workflow type.
- Adapter and model.
- Prompt and completion tokens when available.
- Duration.
- Tool calls.
- Errors.
- Questions.
- Proposals.
- Approval decisions.

Langfuse is deferred. It may be added later without changing Tessella’s core
architecture.