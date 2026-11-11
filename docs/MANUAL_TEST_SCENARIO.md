# Tessella manual test scenario

Click-through checklist to judge whether the app works end to end. Button labels
below are copied from the templates. Each step is **Do** then **Expect**.

Three passes:

- **Pass A**: smoke test with the **Noop** adapter (no LLM needed).
- **Pass B**: full flow with **Hermes** or **Claude Code** (a real agent).
- **Pass C**: negative and safety checks.

## What Noop can and cannot do (read first)

Noop (`app/agents/noop.py`) returns no proposals, no questions and a one-line
summary (`[noop] Executed workflow=... mode=...`). Consequences, from the code:

- **Plan** with Noop: the work item moves to Planning and a PLAN run completes,
  but **no plan approval appears**. The plan fallback parser only looks for
  numbered or bulleted lines in the agent output, and Noop prints none. The card
  then shows "Planning run in progress. No plan awaiting approval yet." plus a
  **Re-plan** button. There is no UI button to leave Planning without an
  approved plan, so **with Noop a work item stays in Planning**.
- So **Implement, Run tests, Move to review, Confirm merged, Answer & resume,
  Reflect-created replans, and agent line comments need Hermes or Claude Code**
  (Pass B).
- With Noop you can still check: registration, vault folder, repo scan and
  note approvals, Memory view and search, creating work items, the Planning
  state, Agent Runs entries, trace spans, OTLP export, the eval suite, the
  theme toggle, and switching projects.
- The Plan run is queued on a background worker (`serve`/`app` start it). The
  redirect happens before the run finishes, so click **Sync** in the sidebar
  (or reload) after a few seconds to see the result.

## Prerequisites

- [ ] **Do:** `uv sync`. **Expect:** completes without errors.
- [ ] **Do:** configure roots. Settings come from environment variables or a
  `.env` file in the repo root, the current directory, or `~/.tessella/.env`:
  `CODE_ROOT` (where new repos live), `VAULT_ROOT` (your Obsidian vault folder),
  optionally `TESSELLA_DATA_DIR`, `TESSELLA_HERMES_BIN`, `TESSELLA_CLAUDE_BIN`,
  `TESSELLA_CLAUDE_MODEL` (default `haiku`). **Expect:** both roots are set,
  otherwise `$CODE_ROOT/...` paths and note proposals fail.
- [ ] **Do:** `uv run tessella doctor`. **Expect:** `[OK]` lines for Python,
  UI bind target `127.0.0.1:8780`, Git, and the roots; no `[FAIL]`.
- [ ] **Do:** `uv run tessella serve` (browser tab) or `uv run tessella app`
  (standalone window). **Expect:** the cockpit loads at http://127.0.0.1:8780
  with the `LOCAL` badge and `127.0.0.1 · PRIVATE RUNTIME` in the sidebar.
- [ ] **Do:** make sure `git` has your identity (`git config user.name` and
  `user.email`) if you want your own name on commits. **Expect:** if not, the
  initial commit still works and is authored as `Tessella`.

## Pass A: smoke test (Noop adapter)

### A1. Register a new repository

- [ ] **Do:** click the project selector at the top of the sidebar, then
  **Register New Repository...**. **Expect:** modal "Register Local Git
  Repository" opens.
- [ ] **Do:** fill PROJECT NAME `Todo CLI Test`, REPOSITORY PATH
  `F:\Code\todo-cli-test` (a path that does not exist yet), OBSIDIAN VAULT
  SUBFOLDER `Projects/TodoCliTest`, TEST COMMAND `uv run pytest` (optional),
  AGENT ADAPTER `Noop (Test)`, leave "Focus workspace immediately" ticked, then
  **Register Project**. **Expect:** redirect to the dashboard with a toast
  `Registered Todo CLI Test`. If it ends with `warning: ...`, note it (Pass A
  still continues).
- [ ] **Do:** in a terminal run `git -C F:\Code\todo-cli-test log --oneline`.
  **Expect:** one commit, `Initial commit`, and a `README.md` in the folder.
- [ ] **Do:** check your vault on disk. **Expect:** folder
  `<VAULT_ROOT>\Projects\TodoCliTest` exists (empty).
- [ ] **Do:** register an **existing non-git folder** the same way (create one
  with a file in it first). **Expect:** it gets `git init`, a README only if it
  had none, and one commit containing your files. An existing git repo with
  commits is left untouched.

### A2. Project switcher and sidebar

- [ ] **Do:** open the project selector. **Expect:** header "SWITCH PROJECT
  WORKSPACE", a count, one row per project with branch and path, a check mark on
  the focused one.
- [ ] **Do:** if you have another project, click it. **Expect:** page reloads
  on the dashboard, the sidebar shows the other project name; click back to
  return. (With only one project, repeat this after A9.)
- [ ] **Do:** look at the sidebar. **Expect:** nav items Workstation, Approval
  Gate, Agent Runs & Traces, Obsidian Memory; RUNTIME STATUS card with ACTIVE
  ADAPTER dropdown showing `Noop (Test)`, two MCP rows, and **Seed from Vault**.

### A3. Scan the repo and propose notes

- [ ] **Do:** click **Obsidian Memory**. **Expect:** page "Obsidian Vault &
  Episodic Memory"; because the vault folder has no notes, a dashed call-to-action
  box with a large **Scan repo → propose notes** button and the text "This
  project's vault folder has no notes yet...".
- [ ] **Do:** click **Scan repo → propose notes**. **Expect:** you land on the
  **Approval Gate** ("Human Approval Gate Queue") with a toast "Repo scanned —
  review the proposed notes below and approve them to write them to your vault.";
  the sidebar badge shows `N Pending`; the Pending tab lists Obsidian note
  proposals (Overview, Decisions, Findings).
- [ ] **Do:** open the **Obsidian Vault Writes** sub-tab. **Expect:** only the
  note proposals; selecting one shows a diff (new file, all additions).
- [ ] **Do:** click **Approve & Execute** on one proposal. **Expect:** it moves
  to Decided History; the file now exists under
  `<VAULT_ROOT>\Projects\TodoCliTest\` on disk (check in Explorer or Obsidian).
- [ ] **Do:** approve the other proposals, then open **Obsidian Memory**.
  **Expect:** cards with category OVERVIEW / DECISION / FINDING and the call to
  action is now a small **Scan repo → propose notes** button (top right of the
  page).
- [ ] **Do:** press the small **Scan repo → propose notes** button again.
  **Expect:** you land on Approval Gate again; if the generated content is
  unchanged you may see new proposals showing "File already exists" drift
  warnings or none. This must not crash.

### A4. Memory search

- [ ] **Do:** in the Memory search box type a word that is in a generated note
  (for example the project name). **Expect:** after about a quarter second,
  results appear below the box with title, path and preview.
- [ ] **Do:** click **Open note →** on a card. **Expect:** the right inspector
  switches to "Vault note" with the note body.
- [ ] **Do:** click **Seed from Vault** in the sidebar. **Expect:** toast
  "Searching cross-project Obsidian vault..."; afterwards either a new pending
  proposal in the Approval Gate or nothing if the vault has no other projects.
  Reject any such proposal (it is just a smoke test).

### A5. Create a work item

- [ ] **Do:** open **Workstation**. **Expect:** Pipeline Overview with the text
  "No work items yet. Create one with New Work Item." and KPI tiles (Pending
  approvals, Open tasks, Worktrees, Est. cost `$0.00` LOCAL).
- [ ] **Do:** click **New Work Item** (or press Ctrl+N). **Expect:** modal "New
  Work Item Intake".
- [ ] **Do:** TITLE & GOAL `Add done command`, KIND `Feature`, spec text any,
  and **untick** "Generate Step-by-Step Plan immediately", then **Create Work
  Item**. **Expect:** a card `#1` with status badge `BACKLOG`; the Workstation
  nav badge shows `1`; stepper Backlog > Planning > Ready > In progress > Review
  > Done with step 1 highlighted.
- [ ] **Do:** click the card header. **Expect:** it expands to show the spec and
  an agent-actions row: **Reflect & replan** and **Research fan-out** (with a
  "Research question" field and a count). **Review diff with agent** appears only
  once the item has a worktree.

### A6. Walk the statuses (as far as Noop allows)

- [ ] **Do:** click **Plan** on the card. **Expect:** toast `#1 → Planning`,
  status `PLANNING`, hint "Planning run in progress. No plan awaiting approval
  yet." with a **Re-plan** button (Noop returns no plan, see above). Click
  **Sync** after a few seconds.
- [ ] **Do:** click **Re-plan**. **Expect:** toast `#1: re-plan requested`, a
  second PLAN run appears in Agent Runs; still no plan approval. Stop here for
  Noop; continue the lifecycle in Pass B.
- [ ] **Do:** filter bar: click **Planning**, **Needs Approval**, **In Progress**,
  **Ready for Review**, **All**. **Expect:** Planning shows the item with
  "Generate Step-by-Step Plan"; the others show "No ... " empty messages.
- [ ] **Do:** click **Reflect & replan** on the card. **Expect:** page reloads to
  the card; with no test results the decision is probably "no action" (no new
  approval). Record what you see.

### A7. Agent Runs, trace and OTLP export

- [ ] **Do:** open **Agent Runs & Traces**. **Expect:** KPI tiles (Total runs,
  Success rate, p50 / p95 latency, Token usage, Total cost), a table with your
  PLAN runs (`plan`, adapter `noop`, `READ_ONLY`, status `COMPLETED`) and an
  "OpenTelemetry Execution Waterfall" for the latest run with its spans.
- [ ] **Do:** click **Export OTLP JSON (Run #N)**. **Expect:** a `.json` file
  downloads; open it and check it has spans.
- [ ] **Do:** click **OpenTelemetry Span Explorer**. **Expect:** note what it
  shows (in the code this tab only switches the button highlight; it shows the
  same explorer panel).
- [ ] **Do:** click the right-side inspector icons. **Expect:** "Run #N events"
  lists the trace events for the latest run.

### A8. Eval harness

- [ ] **Do:** in Agent Runs & Traces click **Eval Harness Suite**. **Expect:**
  "Built-in Eval Suite" with "0 case results" or older results.
- [ ] **Do:** click **Run suite**. **Expect:** a "queued/running" count, the
  panel refreshes every 3 seconds, then rows `suite / case` with `noop`, PASS or
  FAIL, and yes/no for plan validity, scope adherence, tool correctness. Noop may
  FAIL plan-related cases since it proposes nothing; note which.

### A9. Theme, palette, project switch

- [ ] **Do:** click the sun icon in the sidebar quick actions. **Expect:** light
  and dark themes toggle and persist after reload.
- [ ] **Do:** press **Ctrl K** (or click the lightning button). **Expect:** the
  command palette opens; Esc closes it.
- [ ] **Do:** register a second project (path e.g. `F:\Code\todo-cli-test-2`),
  then switch to it with the project selector, check that the Workstation is
  empty for it, then switch back. **Expect:** each project shows only its own
  work items, approvals and runs.
- [ ] **Do:** change **ACTIVE ADAPTER** to `Hermes CLI` and back. **Expect:** page
  reloads and the dropdown keeps your selection; the status chip beside
  RUNTIME STATUS says `CLI MISSING` if the binary is not found, else `HEALTHY`.

## Pass B: full flow with Hermes or Claude Code

Prerequisites: Hermes (with its local model) or the `claude` CLI is installed and
`uv run tessella doctor` is green. Cost note: Claude Code defaults to the
`haiku` model. Use a tiny repo; put a `todo.py` and a `tests/test_todo.py` in the
repo folder and commit them on `main` first (the primary checkout must be
**clean** so your own `git merge` later is trivial).

- [ ] **Do:** set **ACTIVE ADAPTER** to `Hermes CLI` or `Claude Code` for the
  project. **Expect:** reload, selection kept, status `HEALTHY`.
- [ ] **Do:** New Work Item, KIND `Feature`, title `Add done command that marks a
  todo complete`, leave the pre-plan box ticked, **Create Work Item**. **Expect:**
  card in `PLANNING`. (If you left the box unticked, click **Plan**.)
- [ ] **Do:** wait, click **Sync**. **Expect:** an amber "Needs your decision"
  row inside the card with the plan title and "N-step plan", with **Reject** and
  **Approve** buttons. Agent Runs shows a `plan` run `COMPLETED`.
  If no plan appears after the run completes, click **Re-plan**; if it still does
  not, copy the run output (see end).
- [ ] **Do:** click **Approve** inline. **Expect:** toast `#1: approved`, status
  `READY`, hint "Plan approved. Next: implement it in an isolated worktree.",
  stepper step 3 current.
- [ ] **Do:** click **Implement**. **Expect:** toast `#1 → In progress`, status
  `IN_PROGRESS`; the card header shows a branch like `wi/1-...`; the "Worktrees"
  KPI becomes 1. Implement now runs the plan **one step at a time**: it enqueues a
  `continue` run (`WORKSPACE_WRITE`) for the FIRST open step only ("Execute Task
  #N: ..."). The card shows a step checklist, "0 of N steps done", and the hint
  "Step 1 of N running..." (queued, then running; sidebar badge `1 Live`).
- [ ] **Expect (step by step):** when a step's run finishes **and changed files**,
  Tessella commits them as `Task #N: <title>` in the worktree, the step flips to
  `Done ✓ <short sha>`, the counter becomes "1 of N steps done", and the next
  step's run starts on its own (a chain started by **Implement**). Reload the
  page or wait for the run-end refresh to see progress. The inspector LAST RUN
  panel shows a status chip (`COMPLETED` green), the step it ran
  ("Step 2: ...") and, for failures, the error text.
- [ ] **Expect (finish):** after the LAST step is done Tessella runs the worktree
  tests (project test command or a detected runner). If they pass, or no test
  runner exists, the item moves to `READY_FOR_REVIEW` by itself (reason "All N
  steps done; tests passed"). If tests fail, it stays `IN_PROGRESS` and the card
  says "All steps done but tests failed. Run tests / Reflect & replan." Tessella
  never marks the item `Done`: only your **Confirm merged** does that.
- [ ] **Expect (no changes = failure):** if a step's run changes nothing (no
  modified files and no new commit) the run is `FAILED` with "Agent made no
  changes for step N." and the step stays `Open`; the chain stops. If the model
  printed its tool calls as text (a ```json block with `"name": "write_file"` and
  `"arguments"`) the message adds "It printed tool calls as text instead of
  executing them - the model probably doesn't support tool calling; try a
  tool-capable model or Claude Code." The card shows `Failed` on that step with
  the reason, a **Retry step** button, and the hint "Step N failed: ... Retry it,
  or Re-plan." Use **Run step** on any open step to run only that step (a single
  step never chains), or **Continue** (shown when some steps are done and the
  item is idle) to re-enter the chain at the next open step.
- [ ] **Expect (guards):** clicking **Implement** or **Run step** while a run for
  the item is queued/running shows a warning toast instead of starting a second
  run. **Move to review** on a branch with no commits ahead and no uncommitted
  changes shows the warning toast "Nothing to review: branch <branch> has no
  changes." and keeps the status. In the diff panel an empty branch shows "No
  changes on branch <branch> yet - the agent hasn't modified any files. Run or
  retry a step first."; **Open diff** scrolls to and highlights that panel.
- [ ] **Do:** in a terminal run `git -C <repo> worktree list` and
  `git -C <repo> log --oneline wi/1-<slug>`. **Expect:** a worktree under Tessella's
  worktrees dir and commits on the branch; your main checkout still on `main`
  with no changes.
- [ ] **Do:** click **Run tests**. **Expect:** toast `#1: tests finished`; expand
  the card and see test status. A failing result shows the "Automated Tests
  Failed" banner in the diff panel with **Ask Agent to Fix Failing Tests**.
- [ ] **Do:** click **Reflect & replan** (expand the card first). **Expect:** a
  decision from the latest run and test result; if tests failed there may be a
  new pending replan proposal to approve or reject.
- [ ] **Do:** click **Review diff with agent** (visible once a worktree exists).
  **Expect:** a new read-only review run in Agent Runs; its findings come back as
  line comments in the diff.
- [ ] **Do:** add your own line comment: expand the card (click its header, or
  **Open diff** once the item is in review). The full review panel is inside the
  card, below the task list. Click the blue `+` beside a line number in the diff,
  type text, **Save Comment**. **Expect:** a green "Inline Review Note (Line N)"
  block under the line, plus a banner "N Inline Review Comment(s) Pending" with
  **Dispatch Review Comments to Agent**. Click **Resolve** on one comment.
  **Expect:** it shows `resolved` and drops out of the pending count. The panel
  also holds **Run Tests** / **Stream Live**, **Sync with main** (this one runs
  `git merge <default branch>` inside the worktree, never in your main
  checkout), **Audit Dependencies** and, after a failed test run, **Ask Agent to
  Fix Failing Tests**. Each button returns you to the same card with a toast.
- [ ] **Do:** click **Move to review**. **Expect:** toast `#1 → Review`, status
  `READY_FOR_REVIEW`, hint "Next: review the diff, then merge...", buttons **Open diff**, **Merge into main**
  (primary), **Confirm merged → Done** and a collapsed "Merge manually instead" hint.
- [ ] **Do:** click **Open diff**. **Expect:** the card expands to the full diff panel (with line comments).
  Optional: filter **Ready for Review** to see "N commits ahead of main".

### Merging (read carefully)

**Merge into main** (primary button, two clicks) runs `POST /work-items/{id}/merge-into-main`: preflight
(READY_FOR_REVIEW, no active run, clean worktree, primary checkout on the default branch and clean, at least
one commit ahead, tests passed for the worktree HEAD or no runner, no predicted conflicts), then
`git merge --no-ff` in the primary checkout (aborted with `git merge --abort` on failure), then the cleanup
below. Any refusal shows a red toast and changes nothing.

- [ ] **Do:** leave an untracked file in the primary checkout and click **Merge into main**. **Expect:** red
  toast "The primary checkout (main) has uncommitted changes"; nothing changed. Remove the file, click twice.
  **Expect:** toast "#1 merged into main and marked Done" (plus a documentation reminder if notes are pending),
  a merge commit `Merge wi/1-...: <title>` on `main`, worktree and branch gone.
- [ ] **Do:** run the step in a repo without `.gitignore`, run tests, open the diff. **Expect:** no
  `__pycache__`/`*.pyc` in the changed files; if some were committed earlier a "Remove generated files (N)"
  button appears and removes them in one commit (files stay on disk).
- [ ] **Do:** in the diff panel use **Remove from branch** (two clicks) on an added file and on a modified file.
  **Expect:** a commit `Remove <path> (review)` / `Restore <path> from main (review)`; **Comment on file**
  saves a "File comment (whole file)" that **Dispatch Review Comments** sends to the agent.

The manual alternative stays available. "Confirm merged" is confirm-only: `POST /work-items/{id}/merge` needs the human actor, no active run
and a `READY_FOR_REVIEW` item, then checks with
`git merge-base --is-ancestor <branch> <default>` that **you** already merged the
branch. Only then does it remove the (clean) worktree with `git worktree remove`
(no `--force`), delete the branch with `git branch -d` (never `-D`), mark tasks
DONE and the work item `DONE`. It never commits anything for you.

In **your own terminal**, from the main checkout:

```
cd <repo path>
git merge --no-ff wi/1-<slug>
```

then click **Confirm merged → Done**.

- [ ] **Do:** click **Confirm merged → Done** *before* merging. **Expect:** red
  toast "Branch wi/1-... is not merged into main yet. Merge it yourself: cd
  <repo> && git merge --no-ff wi/1-... then click Confirm merged again."; status
  stays `READY_FOR_REVIEW`, branch and worktree untouched.
- [ ] **Do:** leave an uncommitted file in the worktree, merge the branch, click
  **Confirm merged → Done**. **Expect:** refused with "The worktree has
  uncommitted changes: commit or discard them first"; commit or discard, click
  again.
- [ ] **Do:** with the branch merged and the worktree clean, click **Confirm
  merged → Done**. **Expect:** toast `#1 → Done`, status `DONE`, hint "Done.";
  `git -C <repo> log --oneline` shows your merge commit on `main`;
  `git worktree list` no longer lists the worktree; the branch is gone
  (`git branch --list "wi/*"`). If cleanup could not finish you get a warning
  toast and the item is still `DONE`.
- [ ] **Do:** click **Confirm merged → Done** a second time (or reload and
  resubmit). **Expect:** nothing breaks; the route returns to the card without
  error (idempotent for DONE items).
- [ ] **Do:** click the archive icon at the top of the right inspector, choose
  **Export Episodic Note to Obsidian**, then **Archive Now**. **Expect:** toast
  "Handoff note proposed for work item #1. Review it in the approval gate." and
  the page reloads. (The archive dialog's handoff target is the selected work
  item; the code does not create a handoff automatically on merge.)
- [ ] **Do:** open **Approval Gate**, find the handoff proposal, **Approve &
  Execute**. **Expect:** a note under `<VAULT_ROOT>\Projects\TodoCliTest\` (a
  handoff or `Episodes/` note); in **Obsidian Memory** use the **Episodic Memory
  (Episodes/)** tab to see it.
- [ ] **Do:** run **Research fan-out** from an expanded card with a question
  and count `2`. **Expect:** 2 read-only research runs in Agent Runs.

## Pass C: negative and safety checks

- [ ] **Reject:** create a proposal (scan the repo again after editing the repo
  README, or use a plan). In the Approval Gate click **Reject**. **Expect:** it
  moves to Decided History as rejected; no file written to the vault.
- [ ] **Double approve:** on a pending note proposal, double-click **Approve &
  Execute** quickly (or approve, then press Back and approve again). **Expect:**
  the note is written once, the second submit does not create a duplicate or
  crash (exactly-once); the proposal appears once in history.
- [ ] **Invalid path:** register a project with REPOSITORY PATH
  `F:\Code\x\..\..\evil` or a path using a file instead of a folder.
  **Expect:** an error page or message and no project added; check no folder was
  created outside your roots.
- [ ] **Vault path escape:** register with OBSIDIAN VAULT SUBFOLDER
  `../../outside`. **Expect:** registration refused (security violation) and
  neither the repo folder nor any folder outside `VAULT_ROOT` is created.
- [ ] **Duplicate name:** register the same project name again. **Expect:** a
  conflict error, existing project unchanged.
- [ ] **Off-origin POST:** from a terminal, `curl -X POST http://127.0.0.1:8780/projects -d name=x`
  without cookie or Origin. **Expect:** HTTP 403 "Forbidden: missing or
  cross-origin Origin header."
- [ ] **Blocked on user:** needs a real agent that asks a question (for example
  give a work item an ambiguous spec and implement it). If it happens:
  **Expect:** status `BLOCKED_ON_USER`, the stepper shows "needs you" on In
  progress, and the card shows "The agent is asking: ..." with a text box.
  Type an answer, click **Answer & resume**. **Expect:** toast `#1: answer sent,
  agent resuming`, run continues. If the agent never asks, mark this "not
  reachable".
- [ ] **Merge guard:** while a run is `RUNNING`, click **Confirm merged → Done**.
  **Expect:** an error that the merge cannot be confirmed while a run is active.
- [ ] **Not merged:** see the Merging section: unmerged branch is refused with
  the exact `git merge --no-ff` command to run yourself.

## Per-step tests, revert and the card accordion

Use a project whose repo has a test (for example a todo app with `tests/test_todo.py`),
a real model, and a 3-step plan.

- [ ] **Collapsed card:** a work item in progress shows header (id, status, title,
  branch, a **Details ▾** label), the status stepper, ONE line such as
  `1 of 3 steps done · step 2 failed`, and the next-action row. **Expect:** no step
  checklist, description or diff until you click the header.
- [ ] **Expanded card:** click the header. **Expect:** label becomes **Hide details ▴**
  and the step checklist (Run / Retry / Revert per step), description, diff and agent
  actions appear. `/?wi=<id>` still opens the card expanded.
- [ ] **Tests after every step:** let Implement run. **Expect:** after each step that
  changed files, the project tests run before the next step starts (a slow suite shows
  as a longer gap). With no test runner detected the check is skipped.
- [ ] **Failing step:** make a step break the tests (for example tell the model to
  replace `todo.py` with a stub). **Expect:** the step is committed but shown as
  **Tests failed** with `Tests failed after step N: ...`, the task stays open, the chain
  stops, and the card offers **Retry step** and **Revert step** (also inside the
  expanded checklist).
- [ ] **Destructive guard:** a step that removes more than 60% of an existing file
  (needs 8+ lines) is flagged with `Step N rewrote <file> (removed X of Y lines)` on the
  step row and the chain stops; nothing is reverted automatically.
- [ ] **Revert step:** click **Revert** on the newest done or failed step. **Expect:** toast
  `step N reverted`, the file content is back, a new commit `Revert "Task #N: ..."`
  appears in the worktree log, the step is Open again. Check `git log` in the worktree:
  nothing was reset or deleted.
- [ ] **Revert out of order:** click **Revert** on step 1 while step 2 changed the same
  file. **Expect:** a warning toast saying later steps depend on it, the worktree
  unchanged (`git status` clean, no revert in progress). Revert step 2 first, then step 1.
- [ ] **Revert refusals:** create an uncommitted file in the worktree, or start a run,
  then click Revert. **Expect:** a warning toast and no change.
- [ ] **Revert all steps:** click **Revert all steps**. **Expect:** the button changes to
  `Click again to confirm` (reverts to normal after 5 s if you do nothing); the second click
  reverts every step commit newest to oldest and reopens the tasks. No browser dialog appears.
- [ ] **Context pack:** open the run's context pack/prompt for a step run. **Expect:**
  `git_status` shows the worktree branch and path (primary checkout only under
  `primary_checkout`), `untrusted_file_snapshots` holds the current contents of the files the
  step touches, and notes/summary lines are not repeated.
- [ ] **Live output scrolling:** while a run streams, drag the scrollbar of the agent output
  box and hold it for 10+ seconds. **Expect:** the drag is never interrupted and nothing
  jumps; after you release near the bottom it follows new output again, otherwise it stays
  where you left it.

## Documentation on review (needs a real vault)

Use a work item with a worktree that has at least one commit ahead of the default branch.

- [ ] **Reach review:** finish the steps (or click **Move to review**). **Expect:** the card
  (collapsed row and expanded body) shows `Documentation: N note updates pending` with
  **Review notes** and **Approve all notes**. The notes are an `Episodes/<date>-wi-<id>-<slug>.md`
  note plus any of Overview / Decisions / Findings whose scan differs from the vault.
- [ ] **Review notes:** expand them. **Expect:** a diff per note, a badge saying
  "Tessella-generated episode" or "Tessella scan refresh", and per-note Approve / Reject.
  The episode lists steps with commit SHAs, files changed with +/-, tests and runs.
- [ ] **Move to review twice** (back to In progress, then review again). **Expect:** no
  duplicate proposals; the pending ones show refreshed content.
- [ ] **Approve all notes:** click it. **Expect:** toast `N notes written to the vault`; the files
  exist in `<VAULT_ROOT>/<project folder>/` (check in Obsidian); the block disappears. Edit one of
  the vault files by hand before clicking to see a per-note drift failure in the toast while the
  others are still written.
- [ ] **Done with pending notes:** leave a note pending and click **Confirm merged → Done**.
  **Expect:** the item is Done, the toast says `N documentation updates still pending — review
  them`, and the DONE card still shows the block with the same buttons.
- [ ] **Agent summary:** on a card in review click **Draft change summary (agent)** (adapter
  Hermes or Claude Code). **Expect:** a READ_ONLY run; afterwards a pending
  `Episodes/...-summary.md` proposal labelled "agent-written" that needs its own approval.
- [ ] **Auto-write:** tick **Auto-write Tessella-generated notes** in the sidebar runtime card
  (or `tessella project update <project> --auto-approve-notes on`), move another item to review.
  **Expect:** `Documentation updated automatically (N notes)` with links, the files are in the
  vault without clicking, and the approvals show reviewer note `[system] auto-approved: project
  setting`. An agent summary is still pending. A human-edited Overview.md stays pending.
- [ ] **Stale notes are not fed to the agent:** leave an Overview update pending, start a run
  and open its context pack. **Expect:** the Overview entry carries
  `superseded_by_pending_approval` with the proposed content. After approving, change code so
  the scan changes (or edit the vault note to be stale): the entry shows `possibly_outdated: true`
  and is listed after fresh notes. A note with `status: superseded` frontmatter is absent.

## Abandon, reopen and delete a work item

Use a throwaway work item that has a worktree (Implement it once, or click Plan on a coding item and implement).

- [ ] **Abandon, dirty worktree:** edit a file in the item's worktree by hand, expand the card and
  open **Danger zone**. **Expect:** a **Discard uncommitted changes** checkbox is visible. Click
  **Abandon** twice (first click arms it) without ticking it. **Expect:** a warning toast, status
  unchanged, worktree and runs untouched.
- [ ] **Abandon:** tick the checkbox (or use a clean item) and confirm. **Expect:** toast
  `#N abandoned`, the card leaves **All** and appears under the **Abandoned (N)** tab, any queued
  or running run shows CANCELLED, pending approvals show REJECTED with `[system] work item
  abandoned`, the worktree folder is gone, and `git -C <repo> branch --list` still lists
  `wi/N-...`.
- [ ] **Reopen:** on the Abandoned card click **Reopen**. **Expect:** status Ready. Click
  **Implement**: the worktree is re-created on the existing branch with your earlier commits.
- [ ] **Delete permanently:** abandon (or finish) another item, then click **Delete permanently**
  twice. **Expect:** back on the workstation; the toast reads `Deleted work item #N. Branch
  wi/N-... was kept - delete it yourself if you no longer need it: git -C <repo> branch -D
  wi/N-...`; the item, its runs, traces, tasks, approvals and history are gone from Agent Runs
  and Approvals; the branch still exists and the Obsidian vault is unchanged.
- [ ] **Refusals:** an IN_PROGRESS item shows no Delete button and `POST /work-items/N/delete`
  returns 409.
- [ ] **Expanded card:** `N of M steps done` appears once (the collapsed one-line summary hides
  while the card is open). A branch with no commits yet shows no "Already merged" tag.


## Text-form tool calls and revert state (needs a real Hermes run)

1. With Hermes on a small local model (e.g. `qwen2.5-coder:14b`), Implement a plan. **Expect:** if the model prints
   `{"name": "write_file", ...}` instead of calling the tool, the run output shows
   `[TOOL_RESULT] Applied text tool call write_file <path>`, the step is committed (`Task #N: ...`), tests run, and
   the step is Done. Unsupported calls (`run_command`, ...) show "not applied (unsupported in text mode)".
2. Set `TESSELLA_APPLY_TEXT_TOOL_CALLS=0`, restart, repeat. **Expect:** the old FAILED "printed tool calls as text" message.
3. A call with `../x`, `.env` or an absolute path shows `Rejected text tool call ...` and writes nothing.
4. After a failed step retry, the prompt in the run inspector ends with the "print exactly one JSON object per file" hint.
5. With a failed step 4, click **Revert all steps** (two clicks). **Expect:** the card reopens at its top, the toast says
   "Reverted N step(s).", the hint reads "0 of M steps done. Continue implementing.", Continue is offered and there is
   no Retry or failed chip. A new failure afterwards is shown again. Reverting one step resets only that step.

## Test command detection and setup errors

1. Open an expanded work item that is In progress or in Review. **Expect:** a line "Tests: `<command>` (auto-detected)"
   (or "(project setting)") with a small **Change** link. A plain Python repo without pytest installed auto-detects
   `python -m unittest discover -s tests` instead of pytest.
2. Click **Change**, type `python -m unittest discover -s tests -t .` in a project with no `tests/__init__.py`, **Save**.
   **Expect:** toast "Test command set to ...", the line now says "(project setting)".
3. Run the plan (Implement). **Expect:** steps are NOT marked "Tests failed" and the chain keeps going; each step shows an
   amber "Test command couldn't run (the unittest start directory is not importable ...) - tests were skipped. Check the
   project's test command: `...`" and the run trace has a `tests_skipped` event. At the end the item moves to Review
   with "Not tested: ..." in the hint, and the documentation note says "not run - test command error".
4. A real assertion failure (or an ImportError of your own module inside a test) must still show "Tests failed after step N".
5. Click **Change**, clear the field, **Save**. **Expect:** "Test command cleared (auto-detect)" and "(auto-detected)".
   CLI equivalent: `uv run tessella project update <id> --test-cmd ""`.

## If something fails, note:

- The exact **toast text** (it is also in the URL as `?toast=` after a redirect).
- The **work item id**, its status badge, and the button you clicked.
- The **run id** and status from **Agent Runs & Traces**, the run's output and
  trace events (inspector "Run #N events"), and the exported OTLP JSON if relevant.
- The **terminal output** of `uv run tessella serve` at that moment.
- For git problems: `git status`, `git worktree list`, `git branch -a` in the
  repo, and the first lines of `uv run tessella doctor`.
- For note problems: the approval id, target path shown in the approval, and
  whether the file exists in the vault.
- Whether the problem repeats with the Noop adapter or only with a real agent.
