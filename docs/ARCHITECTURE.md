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
    Adapter --> Claude[Claude Code Adapter]
    Adapter --> Antigravity[Antigravity Adapter]

    Hermes --> Worktree[Git Worktree]
    Hermes --> MCP[Local MCP Tools]
    Claude --> Worktree
    Claude --> MCP
    Antigravity --> Worktree

    Orch --> Live[Live Output Hub]
    Adapter -.->|redacted chunks| Live
    Live -.->|SSE replay| UI
    Orch -.->|optional loopback OTLP| Telemetry[Telemetry Push]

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

### Adapter layer

- `CodingAgentAdapter` (`app/agents/base.py`) is the only runtime interface that workflows,
  routes, and the worker see.
- `app/agents/factory.py` is the single construction point: `build_adapter`,
  `canonical_adapter_name` (aliases such as `claude`, `claude-code`, `agy` map to canonical names),
  `binary_for_adapter`, and `resolve_binary` (via `shutil.which`). Routes and the worker both
  delegate to it.
- Registered adapters: `hermes` (`app/agents/hermes.py`), `claude_code`
  (`app/agents/claude_code.py`), and `antigravity` (`app/agents/antigravity.py`); `noop` for tests.
- Adapters receive an `AgentRunRequest` that carries an optional `output_sink`; they report
  output through `request.emit_output()`. Adapters never write to SQLite or Obsidian directly.

### Claude Code adapter

- Runs `claude -p` with `--output-format stream-json`; the prompt is sent over stdin, never as
  an argument.
- `--permission-mode dontAsk`: anything not explicitly allowed is denied rather than prompted.
- Tools are restricted per workflow mode with `--tools`. In `WORKSPACE_WRITE`, Bash is limited to
  an allowlist. A fixed deny list blocks push, merge, rebase, reset, clean, branch deletion, and
  checkout/switch.
- `--strict-mcp-config` loads only the Tessella MCP servers (obsidian read-only and companion
  proposals).
- Default model is `haiku`. Overrides: `TESSELLA_CLAUDE_MODEL`, `TESSELLA_CLAUDE_BIN`,
  `TESSELLA_CLAUDE_MAX_BUDGET_USD`. Cost comes from the reported `total_cost_usd`.

### Antigravity adapter

- Streams output line by line through `Popen`, mirroring the Claude adapter's streaming path.
- The process is registered in `GLOBAL_PROCESS_REGISTRY` so it can be cancelled, and it is
  killed when the run timeout expires.

### Hermes on Windows

- Windows `.cmd` and `.bat` launchers truncate arguments at the first newline and mishandle cmd
  metacharacters. For those launchers the adapter flattens the prompt to a single line and
  replaces `"` and `% ^ & | < >` before building the argument array. `shell=False` is kept.

### Live output hub

- `app/services/live_output.py` defines `GLOBAL_LIVE_OUTPUT`, a per-run, in-memory buffer.
  Each chunk is secret-redacted before it is stored or broadcast.
- Buffers are bounded (`MAX_BUFFER_CHARS` per run, `MAX_TRACKED_RUNS` runs). Consumers read by
  offset, so a late viewer receives buffered text and then live chunks.
- SSE `GET /runs/{id}/stream` replays buffered text. `GET /runs/{id}/live-tokens` returns live text
  only.
- The buffer is transient. SQLite trace events remain the system of record.

### Telemetry push (optional OTLP)

- `app/services/telemetry.py` POSTs the existing OTLP JSON trace for a run after it completes.
  It uses stdlib `urllib` on a daemon thread, started from the `finally` block of
  `worker._execute_run_task`.
- Off by default. Enabled only when `TESSELLA_OTLP_ENDPOINT` is set.
- The endpoint must be an `http(s)` URL with a loopback host. Any other host is rejected with a
  warning.
- Failures are logged and never fail the run. No gRPC.

### Evaluation harness

- `app/services/eval_harness.py` persists scored results in `eval_runs`.
- `POST /projects/{id}/evals/run` enqueues the built-in suite as READ_ONLY marker runs on the
  worker queue. Real adapters never execute in the request thread.
- The worker recognises marker runs and scores them into `eval_runs` after they finish.
- `GET /projects/{id}/evals` renders the results matrix as an HTMX partial.

### Vault search

- `GET /projects/{id}/notes/search?q=` returns the top 10 `NotesRepository.search_notes` hits as
  an HTMX partial.
- Each hit is resolved through `resolve_safe_markdown_path`, so the path jail still applies.
  FTS query tokens are quoted, so special characters do not reach the FTS parser as operators.
- It is read-only. The memory search input uses a debounced `keyup` `hx-get` through
  `htmx-lite.js`.

### Diff review comments

- Comments are pinned to `(file, side, line)` coordinates on a worktree diff. Validation rejects
  path traversal and line numbers below 1.
- `POST /work-items/{id}/comments/{cid}/resolve` marks a comment resolved. The
  `pr_review_comments.resolved` column defaults to 0 and is added by an `ALTER` in `app/db.py`.
- Open comments are injected into the context pack as the `untrusted_review_comments` section.
  They are treated as untrusted data, not instructions.

### Documentation on review

- `app/services/documentation.py` (`DocumentationService.propose_for_work_item`) is called by
  `on_entered_review` whenever a work item enters READY_FOR_REVIEW (step-chain auto move and the
  human transition route). It proposes a deterministic episodic note and refreshed
  Overview / Decisions / Findings notes (scan of the worktree), all linked to the work item and
  idempotent (pending proposals are refreshed, not duplicated).
- `POST /work-items/{id}/approve-notes` approves the item's pending note proposals through
  `ApprovalService.approve`; `POST /work-items/{id}/draft-summary` queues an optional READ_ONLY
  agent summary run. `partials/work_item_docs.html` renders the block on the card.
- `projects.auto_approve_generated_notes` (default 0) lets the system approve the deterministic
  proposals through the same approval path (reviewer note `[system] auto-approved: project setting`).
  Agent-written proposals are never auto-approved.
- `app/services/note_freshness.py` (frontmatter, cached latest scan) lets `ContextPacker` show pending
  note content, flag `possibly_outdated` scan notes and drop `status: superseded` notes.

## Git worktree rules

- The primary repository checkout remains on its default branch.
- Each coding work item receives its own Git worktree.
- Each work item receives a dedicated branch:
  `wi/<work_item_id>-<slug>`.
- Tessella creates and tracks worktrees.
- Agent CLIs operate inside the assigned worktree.
- Tessella never automatically merges, rebases, pushes, or deletes branches. `git merge` runs only from the
  human-clicked **Merge into main** (below) and **Sync with main** (inside the worktree).
- Merge conflict previews are read-only (`git merge-tree --write-tree`, with a classic `merge-tree` fallback).
- **Merge into main** (`POST /work-items/{id}/merge-into-main`, human actor only,
  `WorktreeService.merge_into_default`): preflight refuses (change nothing, 409 / error toast) unless the item
  is READY_FOR_REVIEW, no run is active, the worktree is clean, the primary checkout is on the default branch
  and `git status --porcelain` is empty, the branch has at least one commit ahead, the latest test result for
  the worktree HEAD passed (tests are run if none is cached for HEAD; no runner or a `setup_error` is allowed
  and reported as "untested"), and no conflicts are predicted. It then runs
  `git merge --no-ff --no-edit -m "Merge <branch>: <title>" <branch>` in the primary checkout; a non-zero exit
  triggers `git merge --abort` and a refusal with the git output. Never `--force`, reset, rebase, push or
  `commit -a`. Success continues with the cleanup below (worktree remove without `--force`, `git branch -d`,
  tasks and item DONE, documentation reminder).
- Generated files (`__pycache__/`, `*.pyc`, caches, `node_modules/`, `.venv/`, `*.egg-info/`, `*.log`, and
  `dist/`/`build/`/`coverage/` unless the repo already tracks files there) are never staged by step, push or
  sync commits (`app/services/git_hygiene.py`, `git add -A -- . ':(exclude,glob)...'`). When a worktree is
  created the patterns are appended once to the primary repo's shared `.git/info/exclude` (local, untracked).
  Junk already committed on a branch is untracked by a "Remove generated files from branch" commit
  (`git rm --cached`, files stay on disk) before tests/merge, or via the diff panel button.
- The diff panel lists every changed file with **Remove from branch** (human; added file: `git rm` + commit,
  modified/deleted file: `git checkout <default> -- path` + commit, both revertible) and **Comment on file**
  (a review comment with `line_number = 0`, rendered "(whole file)" in agent prompts and context packs).
- The human may still merge manually. "Confirm merged" (`POST /work-items/{id}/merge`)
  only verifies `git merge-base --is-ancestor`, then removes a clean worktree
  (no `--force`), runs `git branch -d`, and marks the item DONE; it never merges
  or commits.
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