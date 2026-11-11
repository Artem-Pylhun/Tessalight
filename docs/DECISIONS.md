# Architectural Decisions Log — Tessella

> Synchronized automatically from Obsidian on 2026-11-01 16:49:17 (UTC).

---

# Architectural Decisions (Recent)

- PR code reviews are highly interactive and allow instant human-in-the-loop feedback loops back into autonomous agent coding runs.
- Durable architectural decisions in Obsidian propagate deterministically to IDE agent configuration files.
- Worktrees gain zero-cost, local supply-chain vulnerability inspection.
- Hands-free navigation and test execution are supported natively in the browser with zero cloud dependencies.

## 2026-10-27 — Cockpit Aesthetic Overhaul, Client Feature Intake & Safe Architecture Pre-Planning

**Context:** The existing dark mode had generic styling (loud borders, cluttered badges, and uncrafted UI components), work items displayed confusing clusters of simultaneous transition badges side-by-side, users had no structured interface to input large client feature specifications, and there was no streamlined workflow to run safe, read-only architectural pre-planning before coding agents create worktrees and modify files.

**Decisions:**
- **Developer Cockpit Design & Token Overhaul (`app/ui/static/styles.css`)**:
  - Replaced generic dark mode tokens with a bespoke Zinc/Slate developer palette (`--bg: #0b0d13`, `--bg-elevated: #10141f`, `--panel: #141824`, `--border: #212838`).
  - Added subtle elevation, refined Cascadia Code/JetBrains Mono typography, custom scrollbars, and consistent status dot accents (`.status-dot-backlog`, `.status-dot-planning`, `.status-dot-in_progress`, etc.).
- **Client Feature Intake & Safe Architecture Pre-Planning (`partials/work_items.html`, `routes_work_items.py`)**:
  - Added expandable `Client Feature Intake & Architecture Pre-Planning` drawer equipped with a dedicated specification textarea (`.spec-textarea`) for pasting detailed client briefs, requirements, user stories, and acceptance criteria.
  - Added dual actions: **"+ Save to Backlog"** (normal backlog intake) and **"⚡ Create & Pre-Plan Architecture"** (`pre_plan=1`).
  - Safe Pre-Planning logic: Automatically sets status to `PLANNING` and launches a read-only agent run (`WorkflowType.PLAN` in `ExecutionMode.READ_ONLY`) on the primary repository. The agent inspects codebase architecture and posts an implementation plan proposal to the Approval Queue. No isolated worktree or code files are modified until the human reviewer approves the plan.
  - Formatted client specifications display inside an expandable drawer (`.wi-spec-container`) directly on work item cards.
- **Linear-Style Single Status Pill & Dropdown Selector (`partials/work_items.html`, `styles.css`)**:
  - Eliminated the confusing cluster of side-by-side transition buttons (`&rarr; PLANNING`, `&rarr; READY`, `&rarr; ABANDONED`, etc.).
  - Introduced a compact `.status-pill` with a pulsing status dot and native styled dropdown selector (`.status-dropdown`) displaying only valid transitions. Selecting an option instantly posts to `/work-items/{id}/transition` via HTMX.
- **Raycast-Style Command Palette & Developer Productivity (`command-palette.js`, `base.html`, `partials/work_items.html`)**:
  - Created Spotlight-style command palette (`app/ui/static/command-palette.js`) accessible via `Ctrl+K` / `Cmd+K` or topbar button.
  - Supports keyboard navigation (`Up`/`Down`/`Enter`/`Esc`) and instant filtering across developer actions (*"Run Tests"*, *"Audit Dependencies"*, *"Sync Rules"*, *"Toggle PR Drawer"*), workspace project tabs, and active work items.
  - Added instant client-side work item search filter bar (`.wi-filter-strip`) with live title/ID filtering and status tabs (*All*, *Backlog*, *Planning*, *In Progress*, *Review*, *Done*).
  - Added agent prompt accelerator chips (`.prompt-chips-row`) under the coding turn input (*"🧪 Add Tests"*, *"🧹 Refactor"*, *"🛡️ Edge Cases"*, *"⚡ Optimize"*).

**Consequences:**
- Large client briefs and feature requests can be captured directly without loss of fidelity.
- Strict architectural pre-planning guarantees coding agents never touch code or create worktrees until the human reviewer approves the plan.
- The ticket status UI is clean, intuitive, and eliminates UI clutter.
- Developer navigation is fast with instant `Ctrl+K` command execution and real-time client-side filtering.

## 2026-10-28 — Granular Plan Execution, Worktree Safety Net, Client Release Reports & Test Fix Dispatch

**Context:** Following the intake and architectural pre-planning features, users required finer-grained execution of generated plans to prevent coding agents from hallucinating or losing context during multi-step features. Developers also needed a deterministic rollback safety net for bad agent commits, an automated way to compile progress updates for non-technical clients, and targeted automated test remediation.

**Decisions:**
- **Granular Step-by-Step Plan Execution (`partials/work_items.html`, `routes_work_items.py`, `routes_tasks.py`)**:
  - Render approved plan steps as an interactive checklist directly on the work item card.
  - Added single-step agent dispatch (`⚡ Run Step` via `POST /work-items/{id}/tasks/{task_id}/run`), constraining the agent turn strictly to the current task title and description while keeping prior progress in view.
  - Interactive status toggling (`POST /tasks/{id}/toggle`) with real-time HTMX swapping.
- **Worktree Safety Net & Undo Time Machine (`app/services/worktrees.py`, `routes_work_items.py`, `partials/work_item_diff.html`)**:
  - Created zero-risk rollback actions that strictly respect Git safety rules (`shell=False`, no `git reset --hard` or destructive `clean -f`):
    - `🧹 Discard Dirty` (`POST /work-items/{id}/discard-changes`): runs `git checkout -- .` to safely discard uncommitted tracked modifications in the isolated worktree.
    - `⏪ Undo Last Commit` (`POST /work-items/{id}/undo-commit`): runs `git revert HEAD --no-edit` on the dedicated feature branch, cleanly rolling back unwanted agent commits without destroying Git history.
- **Client Release Notes & Progress Report Generator (`app/services/client_reports.py`, `routes_projects.py`, `partials/client_report_modal.html`)**:
  - Added `ClientReportService` to compile completed work items, client specifications, completed checklist tasks, in-progress items, and security audit metrics into an executive Markdown briefing.
  - Integrated a dedicated modal drawer (`GET /projects/{id}/client-report`) with 1-click clipboard copy and 1-click **"📌 Propose Note to Obsidian"** (`POST /projects/{id}/client-report/propose-note`) submitting to the human approval gate.
  - Added shortcut button in the header toolbar and registered `action-client-report` in the `Ctrl+K` command palette.
- **Test Failure Auto-Explainer & 1-Click Fix (`routes_work_items.py`, `partials/work_item_diff.html`)**:
  - Prominently displays automated test failures with error output in the PR review drawer.
  - Added **"⚡ Ask Agent to Fix Failing Tests"** (`POST /work-items/{id}/fix-tests`) button which pre-packages the failed command and failure stack trace into a targeted remediation prompt.

**Consequences:**
- Complex features are safely executed one task at a time, eliminating out-of-scope agent drift.
- Developers can safely undo broken agent edits with a single click.
- Progress reporting to stakeholders is automated and local-first with zero extra effort.
- Failing tests are instantly routed to the agent for targeted fixes without manual prompt copy-pasting.

## 2026-10-29 — Live Test Streaming, Merge Pre-Flight Assistant, Client PDF/HTML Export & Safe Worktree Archiving

**Context:** Developers required real-time visibility into test execution without static browser spinners, proactive detection of merge conflicts before initiating merges with diverged default branches, print-ready executive progress exports for non-technical clients, and safe worktree disk cleanup upon task completion without branch loss.

**Decisions:**
- **Live Worktree Build & Test Streamer via SSE (`app/services/worktrees.py`, `routes_work_items.py`, `sse-stream.js`, `partials/work_item_diff.html`)**:
  - Added `stream_worktree_tests` generator executing the detected test runner with `shell=False` and streaming real-time stdout/stderr lines as Server-Sent Events (`GET /work-items/{id}/test-stream`).
  - Added interactive terminal container `#test-stream-terminal` in the PR drawer with live auto-scroll, real-time elapsed counter, and pass/fail indicators without blocking the UI.
  - Caches final test results into `_WORKTREE_TEST_CACHE` and auto-refreshes review panels on completion.
- **Merge Conflict Pre-Flight Assistant (`app/services/worktrees.py`, `routes_work_items.py`, `partials/work_item_diff.html`)**:
  - Implemented proactive 3-way merge conflict detection before merge: runs `git merge-tree --write-tree` against the default branch and parses `potential_conflicted_files`.
  - Displays high-visibility pre-flight status banners in the PR drawer:
    - If clean: confirms 0 conflicts and offers 1-click **"Pull & Fast-Forward"**.
    - If diverged with conflicts: highlights exact conflicting files and provides a 1-click **"⚡ Ask Agent to Rebase & Resolve"** button (`POST /work-items/{id}/resolve-conflicts`), launching an isolated coding turn instructed to resolve conflict markers cleanly while keeping tests passing.
- **One-Click Client PDF / HTML Export (`app/services/client_reports.py`, `routes_projects.py`, `partials/client_report_modal.html`)**:
  - Added `generate_html_report` to `ClientReportService`, rendering a standalone, print-media optimized report with executive metrics, deliverables breakdown, requirements verification, and security assurance.
  - Added `GET /projects/{id}/client-report/export` endpoint supporting direct print (`?print=1`) using browser print-to-PDF (`@media print` clean layout, page-break avoidance) and file download (`?download=1`).
  - Integrated **"🖨️ Print / PDF"** and **"⬇️ Download HTML"** buttons into the Client Report modal drawer.
- **Safe Git Branch Cleanup & Merge Archive (`app/services/worktrees.py`, `routes_work_items.py`, `partials/work_items.html`, `partials/work_item_diff.html`)**:
  - Added `archive_worktree` and `POST /work-items/{id}/archive-worktree`.
  - Tags the worktree branch permanently as `archive/wi-{id}-{slug}` before safely detaching and removing the worktree directory from disk via `git worktree remove --force`.
  - Clears the worktree assignment in SQLite while strictly preserving all Git branch commits and history (no destructive branch deletion, adhering to `AGENTS.md`).
  - Added 1-click **"🧹 Clean Up Worktree"** buttons to completed work item cards and the PR review drawer.

**Consequences:**
- Test suite execution is transparent with real-time live console streaming.
- Branch divergence and merge conflicts are identified and resolved proactively before human merge confirmation.
- Stakeholder reporting can be printed to PDF or downloaded instantly with zero third-party or cloud dependencies.
- Completed worktrees can be reclaimed from disk safely without risk of losing unmerged work.

## 2026-11-09 — Vendored Cockpit CSS, Claude Code Adapter (Haiku) & Live Output Hub

**Context:** The Figma-ported cockpit only rendered because `app/main.py` served `cockpit.css` from the design folder's absolute path, and its light-theme rules never applied after reload. The Claude Code adapter used a stale model and blocking `subprocess.run`, and live output was lost for viewers who connected mid-run.

**Decisions:**
- Vendor the design stylesheet into `app/ui/static/cockpit.css`; light theme keys off `body.light` as well as `.app-shell.light`. Missing Tailwind utilities live in a bridge block.
- `ClaudeCodeAdapter` runs `claude -p` with stream-json, prompt on stdin, `--permission-mode dontAsk`, per-mode `--tools`, a Bash allowlist for WORKSPACE_WRITE, an explicit deny list (push/merge/rebase/reset/clean/branch deletion), and `--strict-mcp-config` limited to Tessella MCP servers. Default model `haiku`; exact runtime cost is recorded when reported.
- One adapter factory (`app/agents/factory.py`) shared by routes and the worker.
- `AgentRunRequest.output_sink` + `app/services/live_output.py`: adapters push redacted chunks to a bounded in-memory per-run buffer; SSE replays it for late viewers. SQLite traces remain the system of record. Added `/runs/{id}/live-tokens`.
- Not building an interactive PTY terminal (unsafe, no Windows `pty`) or Whisper voice (excluded from M1).

**Consequences:** UI no longer depends on a machine-specific path; Claude Code is usable with Haiku at ~$0.002/turn; live output survives reconnects. Remaining v1 work is tracked in `docs/V1_COMPLETION_PLAN.md`.

## 2026-11-09 — Claude Code Adapter Permission Model & Haiku Default

**Context:** The Claude Code CLI can run with broad tool access and can prompt interactively. Tessella runs it headless from a worker, so an interactive prompt would hang and a broad default would bypass the read-only and approval rules in `AGENTS.md`.

**Decisions:**
- Run `claude -p` with `--output-format stream-json` and send the prompt over stdin.
- Use `--permission-mode dontAsk`, so anything not explicitly allowed is denied and never prompted.
- Restrict tools per workflow mode with `--tools`. In WORKSPACE_WRITE, Bash is limited to an allowlist.
- Keep a fixed deny list: push, merge, rebase, reset, clean, branch deletion, checkout, switch.
- Pass `--strict-mcp-config` so only the Tessella MCP servers load. Agents can only propose through them.
- Default model is `haiku` (`TESSELLA_CLAUDE_MODEL` overrides). Cost is taken from the reported `total_cost_usd`.

**Consequences:** Headless runs cannot stall on a prompt or gain tools outside their mode. Agents still reach Obsidian only through proposals. Haiku keeps per-turn cost low, around $0.0015–0.002 in live checks. Users who want a stronger model must set the env var explicitly.

## 2026-11-09 — Live Output Hub (Transient Buffer, Offset Replay)

**Context:** Viewers who opened a run page mid-run saw no output until the run finished. The previous SSE path also dropped trace events, because stream deltas advanced `last_seq`.

**Decisions:**
- Adapters emit output through `AgentRunRequest.output_sink` / `emit_output()`. Chunks are redacted before they are stored or broadcast.
- `GLOBAL_LIVE_OUTPUT` (`app/services/live_output.py`) keeps a bounded in-memory buffer per run, capped at `MAX_BUFFER_CHARS` and `MAX_TRACKED_RUNS`. Consumers read by offset.
- SSE `/runs/{id}/stream` replays buffered text for late viewers. Stream deltas do not advance `last_seq`. The 60s cap is replaced by the run timeout plus keepalives.
- `/runs/{id}/live-tokens` returns live text only.
- SQLite trace events remain the system of record. The hub is never read for durable state.

**Consequences:** Reconnecting viewers see the output so far. Trace events are no longer dropped. Output is lost on process restart, which is acceptable because the trace store is authoritative. Memory use is bounded.

## 2026-11-09 — Optional Loopback-Only OTLP Push

**Context:** Users want to inspect run traces in a local OpenTelemetry collector. Langfuse and cloud exporters are excluded by `AGENTS.md`, and gRPC would add a dependency.

**Decisions:**
- Off by default. Enabled only when `TESSELLA_OTLP_ENDPOINT` is set.
- Accept only `http` or `https` endpoints whose host is loopback. Any other host is rejected with a warning.
- Use stdlib `urllib` to POST the existing OTLP JSON after a run completes, from a daemon thread started in the worker's `finally` block.
- No gRPC. Failures are logged and never fatal.

**Consequences:** No new dependencies, and no trace data leaves the machine. A misconfigured endpoint cannot fail a run. Only a local collector is supported.

## 2026-11-09 — Eval Runs Enqueued on the Worker Queue

**Context:** The eval harness runs the built-in suite against the project's adapter. Real adapters can take minutes, so running them in a request thread would block the UI and tie up the server.

**Decisions:**
- `POST /projects/{id}/evals/run` only enqueues READ_ONLY marker runs through the worker queue and returns 202.
- The worker recognises marker runs and scores them into `eval_runs` on completion.
- `GET /projects/{id}/evals` renders the matrix from stored results.

**Consequences:** Evals use the same concurrency and cancellation rules as other runs. The request thread never executes an agent. Results are available only after the worker finishes them.

## 2026-11-09 — Hermes Windows Launcher: Prompt Flattening

**Context:** On Windows, Hermes is started through `.cmd` or `.bat` launchers. These truncate argv at the first newline, drop every flag after it, and misparse quotes and cmd metacharacters, so multi-line prompts broke runs silently.

**Decisions:**
- When the binary is a `.cmd` or `.bat` file, collapse the prompt to one line with `" ".join(prompt.split())`.
- Replace `"` with `'`, and replace `% ^ & | < >` with spaces.
- Keep the argument array fixed and `shell=False`. Only the text content changes.

**Consequences:** Prompts sent to Windows launchers lose some formatting and punctuation. Non-Windows launchers are unaffected. The loss of characters is accepted over command truncation or injection.

## 2026-11-09 — Resolved Flag on PR Review Comments

**Context:** Line-indexed diff comments accumulate. Without a resolved state, every open comment would be injected into each context pack forever.

**Decisions:**
- Add `pr_review_comments.resolved INTEGER NOT NULL DEFAULT 0` to `app/schema.sql`.
- Add a migration in `app/db.py` that runs `ALTER TABLE` for existing databases when the column is missing.
- `POST /work-items/{id}/comments/{cid}/resolve` sets the flag. Only open comments enter the `untrusted_review_comments` context section.

**Consequences:** Existing databases upgrade in place with no data loss. Resolving a comment removes it from future prompts without deleting it, so the history stays available.

## 2026-11-09 — No Interactive PTY Terminal, No Whisper Voice (Deferred)

**Context:** Two cockpit elements were in the Figma design: an xterm-style interactive terminal and a microphone control for voice input.

**Decisions:**
- No interactive PTY terminal in the browser. It would give the browser shell access, which breaks the human-controlled and safe-by-default principles, and `pty` is unavailable on Windows. The terminal panel shows the read-only test stream (`/work-items/{id}/test-stream`) instead.
- No Whisper voice. `AGENTS.md` excludes voice from M1, and Web Speech in Chrome is cloud-backed. The control is hidden behind a setting that is off by default.

**Consequences:** These cockpit elements are not built. Revisit only if the M1 exclusions change in `AGENTS.md`.

## 2026-11-09 — Wiring Router, Step Controller and Workflow Graph into Routes; Hermes MCP via Environment

**Context:** `router.py`, `step_controller.py` and `workflow_graph.py` had tests but no routes. Hermes was never given the MCP servers because `hermes chat` has no per-run MCP flag (checked with `hermes chat --help`); it reads `mcp_servers:` from `config.yaml` and expands `${VAR}` from the process environment.

**Decisions:**
- New `app/api/routes_agentic.py`: `POST /work-items/{id}/agent-review`, `POST /work-items/{id}/reflect`, `POST /projects/{id}/research-fanout`, `GET /workflows/graph/{id}`. POSTs are covered by the global Host/Origin middleware and honor only a safe relative `return_to`.
- Agent review and research fan-out only create QUEUED READ_ONLY runs; the worker executes them. A finished review run (marked in its prompt) is turned into PR line comments by the worker. Nothing is written directly.
- Reflect runs a deterministic DECIDE and, on failure, creates at most one PENDING `propose_plan` (`replan=true`) via `ApprovalService`. Fan-out is capped at 3.
- `HermesAgentAdapter` exports per-run `TESSELLA_*` env; `python -m app.agents.hermes` prints the one-time `mcp_servers:` snippet. `TESSELLA_HERMES_MCP_FLAG` optionally names a flag (empty by default); the reject-and-strip fallback remains.

**Consequences:** Hermes needs a one-time `config.yaml` registration to use the MCP tools. No agent runs in a request thread, and humans remain the only approvers.

## 2026-11-10 — "Confirm merged" Is Confirm-Only; Diff Review Panel Lives in the Cockpit Card

**Context:** `POST /work-items/{id}/merge` ran `git merge --no-ff` itself, auto-committed a dirty worktree, force-removed the worktree and deleted the branch. That contradicted `AGENTS.md` ("never run `git merge`") and could silently lose work. Separately, `work_item_diff.html` (line comments, test streaming, sync, dependency audit) was not rendered anywhere in the cockpit.

**Decisions:**
- The route now only verifies and cleans up. The human merges in their own terminal. The service checks `git merge-base --is-ancestor <branch> <default>`; if the branch is not merged it refuses (409 for JSON/htmx, a redirect with an error toast for form posts) with the exact command to run.
- Never auto-commit. A dirty worktree refuses the confirmation. Cleanup uses `git worktree remove` without `--force` and `git branch -d` (never `-D`); failures are reported as warnings and the item is still marked DONE. Only `READY_FOR_REVIEW` items can be confirmed (no more implicit status walking); DONE stays idempotent.
- The primary checkout no longer needs to be clean or on the default branch because the ancestry check does not depend on it.
- The full `work_item_diff.html` panel is rendered inside the expanded work-item card (replacing the plain diff). Its forms carry `return_to=/?view=workstation&wi=<id>` and a toast; the work-item routes it uses redirect back through the shared `back_redirect` helper for plain form posts.
- `git merge <default>` still exists only in "Sync with main" and conflict resolution, run inside the item's worktree (never the primary checkout); it is a human-initiated button and is flagged for a follow-up decision.

**Consequences:** Tessella cannot land code on the default branch. Users merge first, then confirm. Tests that expected the route to merge were rewritten to merge manually first.

## 2026-11-11 — Implement Runs the Plan Step by Step; Write Runs That Change Nothing Fail

**Context:** Implement launched one WORKSPACE_WRITE run with every step in the prompt, so plan tasks were never marked DONE, a local model that only printed its tool calls as text still ended `COMPLETED` with an empty worktree, and the per-step checklist existed only in the "In Progress" filter panel.

**Decisions:**
- Implement enqueues a run for the first open task only (`StepChainService.enqueue_task_run`, shared with `POST /work-items/{id}/tasks/{task_id}/run`). The prompt carries a `[tessella:chain]` marker; no schema change. Single "Run step" runs carry no marker and never chain.
- The one chain hook is `RunService.execute_with_adapter` (a wrapper around the old body): after a COMPLETED chain-marked task run it enqueues the next open task (QUEUED for the background worker, or runs it inline when the sync caller passes `chain_adapter_factory`). Answer & resume keeps `task_id` and the marker so the chain continues after a PAUSED_ON_USER step.
- A step or implement-fallback write run is compared by a worktree fingerprint (HEAD plus status plus diff) taken before and after. No difference means FAILED with "Agent made no changes for step N." (plus a hint when the output holds text-form tool calls); the task stays OPEN and the chain stops. Resume runs skip the check because their baseline is unknown.
- When the last step is DONE the worktree tests run (reusing `WorktreeService.run_worktree_tests`). Pass or no runner moves the item IN_PROGRESS to READY_FOR_REVIEW with actor AGENT; failure keeps it IN_PROGRESS. DONE stays human-only.
- "Move to review" is refused (warning toast, 409 for JSON) for a coding item whose branch has no commits ahead and no uncommitted changes. One shared step checklist (now `partials/work_item_steps.html`); the inspector shows run status, step and error.

**Consequences:** One active write run per work item is enforced at Implement and Run step with a toast. Progress is derived from tasks and runs, so no new state is stored. Test results shown on the card come from the in-memory test cache, so after a server restart "tests failed" is forgotten until tests run again.

## 2026-11-11 — Per-Step Verification and Revert via `git revert` in the Worktree

**Context:** A local model replaced a working `todo.py` with a stub in step 1. The step was committed and marked DONE because tests only ran after the last step, so steps 2 and 3 built on the damage. The context pack also showed the primary checkout instead of the worktree and carried no file contents, so the model edited blind.

**Decisions:**
- Every Implement / Run step run (tagged `[tessella:verify]`; the StepController loop is untouched) runs the project tests right after its commit (`StepChainService.verify_step`, reusing `run_worktree_tests`; no detected runner means skip). A plain `test_*.py` layout now also resolves to `python -m pytest -q`.
- A failing step is still committed (so it can be inspected or reverted) but the run becomes FAILED with `Tests failed after step N: <first lines>`, the task goes back to OPEN and the chain stops. The same hook flags a step whose commit removes more than `DESTRUCTIVE_REMOVED_RATIO` (60%) of a pre-existing tracked file with at least `DESTRUCTIVE_MIN_LINES` (8) lines (`git diff --numstat` of the step commit) with `Step N rewrote <file> (removed X of Y lines)`. Nothing is reverted automatically; the human decides. The final all-done check reuses a passing run on the same HEAD instead of running tests twice. No schema change: the state is derived from the run error text and the commits.
- Human-only revert: `POST /work-items/{id}/tasks/{task_id}/revert` and `POST /work-items/{id}/revert-all-steps` run `git revert --no-edit <sha>` in the worktree only (never reset, merge, rebase, push or clean). They refuse a dirty worktree, an active write run or a non-IN_PROGRESS item. On conflict they run `git revert --abort` and tell the user to revert later steps first (newest first). Step commits are found by subject (`Task #N:`), and a newer `Revert "Task #N:` commit marks a step as reverted. Success reopens the task. "Revert all" asks for a second click in page JS instead of `confirm()`.
- The step prompt now says to edit existing files in place, keep behaviour and tests passing and read files before changing them. The context pack reports the worktree under `git_status` (primary checkout minimal under `primary_checkout`), adds path-jailed, redacted, size-capped `untrusted_file_snapshots`, and dedupes notes and rolling-summary lines.
- UI: the work-item card is an accordion (header with a **Details** toggle, stepper, one-line progress and next action collapsed; the single step checklist, description, diff and actions expanded). The checklist lives in `partials/work_item_steps.html`. Background panel polls and live-output rendering pause while a pointer button is held, and the live output appends chunks and only follows when the user is near the bottom.

**Consequences:** Each changed step costs one test run, so slow suites slow Implement down (a project `test_command` or fixing the runner is the lever). Reverting is itself a commit on the work item branch and appears in the diff. The "tests failed" message depends on `run.error_message` text conventions (`VERIFY_FAILED_PREFIX`).

## 2026-11-11 — Documentation Proposed on Entering Review; Opt-In Auto-Write for Deterministic Notes

**Context:** Vault notes (Overview, Decisions, Findings, episodes) went stale as soon as work items finished, an unapproved or old note kept steering agents through the context pack, and approving each note was a separate trip to the approval queue.

**Decisions:**
- `DocumentationService` (`app/services/documentation.py`) runs when a work item enters READY_FOR_REVIEW, from the two places that happen (the step-chain auto move and the human `POST /work-items/{id}/transition`) through the best-effort helper `on_entered_review`, which can never fail a transition. It proposes, linked to the work item and without any LLM: an episodic note `<project folder>/Episodes/<date>-wi-<id>-<slug>.md` built from the database and read-only git (steps with commit SHAs, reverted / failed / tests-failed steps, files changed with +/-, latest test result, runs and adapters, open review comments), and updates of Overview / Decisions / Findings from a scan of the work item's worktree. A vault note the scanner no longer produces gets a short "nothing detected" stub proposal; files are never deleted. This replaces the older DONE-time episode proposal (kept only when no review-time episode exists).
- Proposals are idempotent: a still-PENDING proposal for the same path is refreshed (`ApprovalService.refresh_pending_payload`, which never touches decided rows) instead of duplicated; unchanged notes produce no proposal; an agent-written pending proposal for the same path is never overwritten. Payloads carry `origin: tessella-generated | tessella-scan`; agent proposals carry a `run_id` and are labelled "agent-written" in the UI.
- One-click approval on the card: `POST /work-items/{id}/approve-notes` approves every pending NOTE proposal of the item through `ApprovalService.approve` (exactly-once claim, path jail, SHA-256 drift check; a failing note stays pending and is reported in the toast). Plan approvals are excluded. "Confirm merged → Done" still works with pending notes and says how many are left; DONE cards keep the documentation block until resolved.
- Optional agent summary: `POST /work-items/{id}/draft-summary` queues a READ_ONLY run that asks the project's adapter to call `propose_obsidian_note` for `Episodes/...-summary.md`. Never automatic, never auto-approved.
- Context pack: a vault note with a PENDING update proposal is shown with the proposed content flagged `superseded_by_pending_approval: <id>` (excluded when the proposal is a stub); scan-generated notes and the Overview / Decisions / Findings names that disagree with the latest scan of the working tree get `possibly_outdated: true`, are ordered last and shrunk first under the byte budget; notes with `status: superseded` frontmatter are dropped. The scan is cached in-process per (directory, HEAD, working-tree status).
- New project setting `auto_approve_generated_notes` (INTEGER NOT NULL DEFAULT 0, added by an idempotent `ALTER` in `app/db.py`; `tessella project update --auto-approve-notes on|off`; checkbox in the sidebar runtime card). When ON the deterministic proposals above are approved right after creation by the system through the normal `ApprovalService.approve` path with reviewer note `[system] auto-approved: project setting` and a `work_item_events` row with actor `system`. Agent-written proposals are never auto-approved. A note that already exists and is not machine-generated (no `source: tessella-*` frontmatter, no scanner heading) is also left pending, so the standing approval never overwrites a human-curated note. AGENTS.md Obsidian rules carry the matching exception.

**Consequences:** Entering review costs one repo scan and a few git calls. The latest test result in an episode comes from the in-memory test cache, so it can read "not recorded" after a restart. A scan refresh proposes an Overview update whenever the generated body differs from the vault file, including a human-edited Overview (visible as a diff; never auto-written).


## 2026-11-11 — Soft Abandon and Hard Delete of Work Items; Branches and the Vault Are Never Deleted

**Context:** Work items could only be walked forward; throwaway or mistaken items stayed in the cockpit forever.

**Decisions:**
- **Abandon** (`POST /work-items/{id}/abandon`, human only, `WorkItemLifecycleService`) is a soft removal: it cancels QUEUED/RUNNING/PAUSED runs through `RunService.cancel_run` (process registry kill), rejects PENDING approvals of the item with `[system] work item abandoned`, ends the active session, removes the worktree with a plain non-forced `git worktree remove`, then transitions to ABANDONED. A worktree with uncommitted changes is refused (warning toast / 409) unless `discard_changes=1`, which first runs the existing discard helper; untracked files that survive it still block removal because Tessella never runs `git clean`. Every refusal happens before any state changes. Tasks and history stay. **Reopen** is the existing human ABANDONED -> READY transition; `ensure_worktree` re-creates the worktree on the existing branch.
- **Delete permanently** (`POST /work-items/{id}/delete`, human only) is allowed only for ABANDONED or DONE items with no active run or session. In one `BEGIN IMMEDIATE` transaction it deletes the item's trace events, spans, handoff packets, tasks, approvals, DB note rows (+ FTS), PR review comments, work item events, runs, sessions and the item itself; other items are untouched. `work_item_events` keeps its `ON DELETE RESTRICT` FK and append-only triggers: the lifecycle service drops and re-creates only the delete trigger inside that same transaction (SQLite DDL is transactional), so no schema change is needed and accidental deletes elsewhere stay blocked. In-memory caches (live output buffers, test and audit caches) are cleared.
- **Tessella never deletes the Git branch and never touches Obsidian here.** The success toast tells the human the exact `git -C <repo> branch -D <branch>` command. Vault notes written earlier remain in the vault.
- UI: a Danger zone on the expanded card (two-click confirm, no `confirm()`), an **Abandoned (N)** filter tab (ABANDONED items are hidden from **All**), and a **Reopen** button on abandoned cards. The Workstation badge still excludes DONE/ABANDONED. Two small fixes: the collapsed steps summary is hidden while a card is open, and "Already merged" only shows when the branch has its own commits (tip differs from the default branch).

**Consequences:** Deleted history cannot be recovered. Leftover branches accumulate until the human removes them. A reopened item whose branch was deleted by hand starts a fresh branch from the default branch.


## 2026-11-11 — Apply Text-Form Tool Calls from Local Models; Step State Resets After Revert

**Context:** Local Ollama models (e.g. qwen2.5-coder:14b with a 4k context) often end a step by PRINTING `{"name": "write_file", "arguments": {...}}` instead of calling the tool. The step then failed with "Agent made no changes ... printed tool calls as text" even though the intended change was fully described. Separately, after **Revert all steps** the card still showed the old failed run, because step state came from the latest run per task.

**Decisions:**
- `TextToolCallApplier` (`app/services/text_tool_calls.py`) parses printed calls (fenced or bare JSON, several per output, duplicates removed, the Hermes Windows-backslash sanitising reused) and applies only `write_file`/`create_file`, `edit_file`/`str_replace`/`replace_in_file` (exact-once match; `old_str`/`old_string`/`search` style names accepted) and `append_file`. Everything else (`run_command`, shell, delete, move, git, ...) is ignored and traced as "not applied (unsupported in text mode)". Nothing is ever executed.
- Safety: paths are resolved against the worktree with `Path.resolve()`; absolute paths, `..` escapes, `.git`, any dotfile/dot-directory (`.env`, `.github`), symlinks, binary-looking content and files over 256 KB are rejected; writes are atomic (temp file in the same directory, flush+fsync, `os.replace`); an existing file's CRLF/LF style is preserved. Each call records a `tool_result` trace (`[TOOL_RESULT] Applied text tool call write_file todo.py` or the rejection reason) and applied paths are added to the run summary.
- It runs in `RunService` after the adapter returns and before the no-change check, only for WORKSPACE_WRITE runs with a worktree working directory, only for adapters in `TEXT_TOOL_CALL_ADAPTERS` (`hermes`; Claude Code executes tools natively) and only when `TESSELLA_APPLY_TEXT_TOOL_CALLS` is not `0`/`false`/`off` (`Settings.apply_text_tool_calls`). If nothing could be applied the original FAILED message is unchanged.
- A Hermes step retried after a "printed tool calls" failure gets a short extra instruction: use the file tools, or print exactly one JSON object per file with the COMPLETE new file content (the context pack already contains the current file snapshots).
- **Why this does not break "agents propose; Python validates and executes":** the human started the WORKSPACE_WRITE run on an isolated worktree, which is exactly where the agent's own file tool would have written. The applier is deterministic code that only performs what the agent's tool call would have done, under a stricter path jail than the tool, with no command execution. Every change is committed per step, tested, checked by the destructive-change guard, revertable, and reviewed before a human merges. Nothing reaches the primary checkout, Obsidian, or approval state. AGENTS.md carries the matching narrow exception.
- Step state after revert: a successful single or all-steps revert appends a `work_item_events` row (`event_type='updated'`, `detail.action='step_reverted'`, `task_id`, `after_run_id` = latest run id of that task at that moment; no schema change because the event_type CHECK is unchanged). `build_step_views` ignores runs with an id up to `after_run_id` for that task, so old failed / verification-failed / destructive-warning flags disappear while a NEW failure is shown again. Revert-all also resets steps that never had a commit. The revert redirect toast now states what was reverted, and an opened card scrolls to its top.

**Consequences:** A model that prints a wrong edit is rejected with a reason rather than guessed at; whole-file `write_file` of a stale snapshot can still overwrite content, which the destructive-change guard and per-step revert exist to catch. Run history is untouched (runs stay in Agent Runs); only the checklist ignores them.

## 2026-11-11 — Test Setup Errors Are Not Step Failures; Test Command Is Visible and Editable

**Decision:** A test run is classified as `passed`, `failed` (tests ran, some failed) or `setup_error` (the runner could not run the tests). `classify_test_result(command, exit_code, output)` in `app/services/worktrees.py` uses one pattern table (`SETUP_PATTERNS`, plus pytest exit codes 4 and 5). Setup errors: runner missing or not launchable, unittest "Start directory is not importable" or a failed import of the test directory itself, "Ran 0 tests"/"NO TESTS RAN", npm "Missing script: test", go "no Go files", cargo "could not find `Cargo.toml`". An `ImportError` of the project's own module inside a test (for example `cannot import name 'count_items' from 'todo'`) stays `failed`: that is caused by the code. `run_worktree_tests` returns `status`, `reason`, `command`, `command_source` and still `passed` (true only for `passed`).

- **Chain behaviour (chosen: continue with a loud warning, not stop):** on a setup error the step commit is kept, the task is DONE (as when no runner exists), and the warning "Test command couldn't run (<reason>) — tests were skipped. Check the project's test command: `<command>`." is recorded as a `tests_setup_error` work-item event (shown on the step, with `build_step_views`), as a `tests_skipped` GUARDRAIL trace event on the run, and on the card hint. At the end of the chain `finish_if_all_done` still moves the item to READY_FOR_REVIEW (outcome `review_untested`), but the transition reason, the review hint ("Not tested: ...") and the episodic note ("Tests: not run — test command error") carry the warning. **Why not stop:** the problem is in the project's test setup, which the agent cannot fix and the user cannot fix by retrying the step; stopping blamed the step and blocked the whole plan. Continuing is safe because nothing is merged or marked DONE automatically, a human still reviews the diff, and the "tests were not run" state is impossible to miss. Real failures still stop the chain with "Tests failed after step N".
- **Fallback for Python repos:** plain `test_*.py` repos use `python -m pytest -q` only if `python -c "import pytest"` succeeds for the interpreter that will run it (fixed argv, cached per executable), otherwise `python -m unittest discover -s tests` (or `-s .`). When an auto-detected (not custom) command hits a setup error and a fallback exists, it is retried once; the result reports the command that actually ran (`fallback_from` names the original). A project/custom command is never silently replaced.
- **Visibility:** the card shows "Tests: `<command>` (auto-detected | project setting)" with a **Change** inline form posting to `POST /projects/{id}/test-command` (same-origin `return_to` + toast). An empty value clears the custom command (auto-detect); `ProjectService.update_project` and `tessella project update --test-cmd ""` treat `""` as clear and only `None` as unchanged.

**Consequences:** A broken test command no longer fails or stops good steps, but it can let a plan reach review untested; the warnings (step, card, review hint, note) are the mitigation. Streamed/manual test runs also carry the status and show an amber "couldn't run" banner instead of "Tests failed".

## 2026-11-11 — Human-Clicked "Merge into main"; Junk Never Committed; File-Level Review Actions

**Context:** Confirm-only merging forced the user to leave the UI and run `git merge` by hand; step commits used `git add -A` and committed `__pycache__/*.pyc` in repos without `.gitignore`; reviewers could not drop or comment on a whole file.

**Decisions:**
- AGENTS.md rule relaxed with explicit user approval: `git merge` runs only when a human clicks **Merge into main** (after preflight checks; aborted with `git merge --abort` on failure) or **Sync with main** inside the worktree. Rebase, push and `-D` stay forbidden; agents and automation never merge. `WorktreeService.merge_into_default` + `POST /work-items/{id}/merge-into-main` (human actor only, JSON 409 on refusal) preflight: READY_FOR_REVIEW, no active run, clean worktree, primary on default branch with empty `git status --porcelain`, branch ahead by at least one commit, tests passed for HEAD (run if not cached; no runner / `setup_error` allowed and reported as untested), no conflicts from `git merge-tree --write-tree` (classic `merge-tree` fallback). Then `git merge --no-ff --no-edit -m "Merge <branch>: <title>"`, then the existing cleanup (worktree remove without `--force`, `git branch -d`, DONE with human actor). The confirm-only "Confirm merged" path is unchanged and remains as the secondary button.
- `app/services/git_hygiene.py`: all step/push/sync commits stage with `git add -A -- . ':(exclude,glob)...'` (fixed argv; working tree untouched). The junk list is a module constant; `dist/`, `build/`, `coverage/` are only junk when the repo does not already track files under them. Junk patterns are appended once to the primary repo's shared `.git/info/exclude` (local, untracked) when a worktree is created. Junk already committed on a branch is removed with `git rm --cached` + commit "Remove generated files from branch" (before tests and merge, or via a diff-panel button). Test results now carry `head_sha` so "tested at HEAD" can be checked.
- Review panel: **Remove from branch** (added file: `git rm` + commit; modified/deleted: `git checkout <default> -- path` + commit; path-jailed, no dotfiles/.git, must be in the branch's changed files, refused with an active run or dirty worktree; revertible by `git revert`). File-level comments use `line_number = 0` (diff_side `new`), so no schema migration was needed; they are marked "(whole file)" in dispatch prompts and context packs.
- `TextToolCallApplier` additionally applies `delete_file`/`remove_file` (jailed, existing regular file only; the step commit makes it revertible). AGENTS.md exception now says write/edit/append/delete.

**Consequences:** One click merges with safety checks, but a merge now mutates the primary checkout (only when it is clean and on the default branch). A conflicting or failing merge is aborted and leaves HEAD unchanged. Repos that deliberately track `*.log` or `__pycache__` files should expect them to be excluded from new step commits.
