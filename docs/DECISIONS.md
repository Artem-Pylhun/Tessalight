# Architectural Decisions Log — Tessalight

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
