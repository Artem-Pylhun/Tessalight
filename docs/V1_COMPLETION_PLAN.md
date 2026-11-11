# V1 Completion Plan — Handoff

Status as of 2026-11-09. Goal: every element the Figma-ported cockpit shows is either backed by
real data/behavior or removed. Work top to bottom; run `uv run pytest -q` after each step.

Design source (reference only, do not import at runtime): `F:/Code/Tessella Developer Cockpit (1)/src/`
(`App.tsx` markup, `index.css` styles).

## Done in the previous session

- **Theme / CSS**: `app/main.py` had a route serving `cockpit.css` from the design folder's
  absolute path — removed. `app/ui/static/cockpit.css` is now the full design stylesheet (Tailwind
  import dropped; `.app-shell.light` widened to `:is(body.light, .app-shell.light)` so the saved theme
  applies on reload and to modals outside the shell). A "TESSELLA BRIDGE" block at the end adds
  utilities Tailwind used to supply (`.hidden`, `.btn-primary`, `.btn-icon`, `.htmx-indicator`).
- **Sidebar** (`partials/cockpit_sidebar.html`): removed fake fallbacks (`or 2`, `1 Live`,
  `Alex Chen`, MCP `12ms/8ms`, ExpenseSplitter placeholders). Backed by new context keys
  `operator_name`, `mcp_servers`, `adapter_health` in `build_dashboard_context` (`app/api/deps.py`),
  tested in `tests/test_dashboard_runtime_context.py`. Runtime badge shows "CLI MISSING" when the
  focused project's adapter binary is not on PATH.
- **Claude Code adapter** (`app/agents/claude_code.py`): stream-json + partial messages, prompt over
  stdin, `--permission-mode dontAsk`, per-mode `--tools`, Bash allowlist in WORKSPACE_WRITE, explicit
  deny list (push/merge/rebase/reset/clean/branch -d/checkout/switch), `--strict-mcp-config` with
  Tessella MCP servers (+ `--run-id`, `PYTHONPATH`), exact `total_cost_usd` → `AgentRunResult.cost_usd`.
  Default model `haiku` (`TESSELLA_CLAUDE_MODEL`, `TESSELLA_CLAUDE_BIN`,
  `TESSELLA_CLAUDE_MAX_BUDGET_USD`). Live-verified on claude-haiku-5-5 (~$0.0015/turn).
- **Single adapter factory** `app/agents/factory.py` (`build_adapter`, `canonical_adapter_name`,
  `binary_for_adapter`, `resolve_binary` via `shutil.which`). Routes and worker delegate to it.
- **Live token streaming (gap #1)**: `app/services/live_output.py` (`GLOBAL_LIVE_OUTPUT`) — per-run
  redacted, bounded buffer with offset replay. `AgentRunRequest.output_sink` / `request.emit_output()`.
  RunService passes the sink. Hermes + Claude stream through it. SSE `/runs/{id}/stream` now replays
  buffered live text for late viewers, stream deltas no longer advance `last_seq` (that bug dropped
  real trace events), 60s cap replaced by run timeout + keepalives. New `/runs/{id}/live-tokens`
  (live text only).

## Work list (all done as of 2026-11-09)

Test suite: 212 passing (`uv run pytest -q`).

1. **DONE — Antigravity streaming** — `app/agents/antigravity.py` streams via Popen line by line,
   registered in `GLOBAL_PROCESS_REGISTRY`, killed on timeout.
   Original brief: `app/agents/antigravity.py` uses `subprocess.run`; switch to Popen
   line streaming via `request.emit_output` + `GLOBAL_PROCESS_REGISTRY` (mirror Claude's
   `_run_streaming`). Add a test with a mock script.
2. **DONE — Demo data removed from cockpit partials** — partials bound to real context
   (`run_metrics`, `latest_run_spans` added); no hardcoded names, run numbers, or "(Demo)" labels.
   Original brief: audit remaining cockpit partials for demo data — `cockpit_workstation.html`,
   `cockpit_inspectors.html` ("Good morning, Alex", "Write episodic memory to vault (Demo)",
   "Live Run #38", hardcoded timestamps/tokens), `cockpit_approvals.html`, `cockpit_runs.html`,
   `cockpit_memory.html`, and the mobile header in `dashboard.html`. Rule: bind to context
   (`approvals`, `runs`, `briefing`, `work_items`, `wi_tasks`, `pending_approvals_count`,
   `active_runs_count` …) or render an empty state. Grep for `or [0-9]`, names, `#38`, `Demo`.
   Inspector live-run card must use `data-stream-run-id` so `sse-stream.js` attaches.
3. **DONE — Fake JS actions in `dashboard.html`** — archive, handoff, and trace export wired to real
   routes; gate subtabs filter by `data-proposal-type`.
   Original brief: `executeArchiveAction` (toast with "wt/7-split-bill"):
   POST `/work-items/{id}/archive-worktree` (exists) for the selected item; episode option → existing
   handoff/propose-note route; trace export → link to `GET /runs/{id}/spans.json`.
   `triggerExportTraces` ("Run #38") → same link for the latest run. `switchGateSubtab` only toasts →
   filter `.gate-queue` items by `data-proposal-type`.
4. **DONE — Legacy partials light theme** — inline dark hex literals replaced with CSS variable
   tokens; semantic accents kept.
   Original brief: `work_items.html`, `work_item_diff.html`, `run_inspector.html`,
   `approvals.html`, `client_report_modal.html`, `settings_drawer.html` have ~160 inline hex colors.
   Replace dark literals with tokens (`var(--card)`, `var(--panel)`, `var(--border)`, `var(--text)`,
   `var(--muted)`); keep semantic accents (emerald/rose/amber) but use `color-mix` or the tone
   classes. Screenshot both themes to verify (see "Verifying UI" below).
5. **DONE — Gap #5 live vault search** — `GET /projects/{id}/notes/search?q=` returns path-jailed
   top-10 hits; memory search input is debounced via `htmx-lite.js`.
   Original brief: `GET /projects/{id}/notes/search?q=` → HTMX partial of top-N
   `NotesRepository.search_notes` hits (path-jailed, read-only). Wire the memory search input with
   `hx-get` + `hx-trigger="keyup changed delay:250ms"` (check `htmx-lite.js` supports triggers; it
   is a custom minimal lib — extend it if needed). Tests: results, empty query, FTS special chars.
6. **DONE — Gap #6 eval harness** — `POST /projects/{id}/evals/run` enqueues on the worker queue;
   `GET /projects/{id}/evals` renders the matrix partial; placeholder subtab replaced.
   Original brief: `app/services/eval_harness.py` exists (persists `eval_runs`). Add
   `POST /projects/{id}/evals/run` (runs a small built-in suite against the project's adapter, via the
   worker queue, never in the request thread for real adapters) and `GET /projects/{id}/evals`
   (matrix partial). Replace the placeholder "Eval Harness Suite (P2)" subtab with the real table.
7. **DONE — Gap #2 line-indexed diff comments** — comments pinned by (file, side, line) with
   validation; resolve route added; open comments injected into the context pack.
   Original brief: check `app/services/pr_comments.py` (exists, used in
   tests) and `work_item_diff.html` (`inline-comment-composer`, `diff-pinned-comment` classes already
   present). Add `(file_path, new_line)` coordinates to `WorktreeService.get_worktree_diff` hunks,
   render per-line "+" buttons, POST comments with coordinates. Feed open comments into the next
   agent prompt (context pack).
8. **DONE — Gap #3 OTLP push** — optional, loopback-only, stdlib `urllib`, off by default, never
   fatal (`app/services/telemetry.py`).
   Original brief: optional background exporter: `TESSELLA_OTLP_ENDPOINT` (e.g.
   `http://127.0.0.1:4318/v1/traces`), stdlib `urllib` POST of the existing OTLP JSON after each run
   completes; loopback-only validation; failures logged, never fatal. Off by default. No gRPC.
9. **DONE — Fix the 4 pre-existing failing tests** — all four pass; suite at 212 passing.
   Original brief (real bugs, not test rot, except where noted):
    - `test_cross_milestone_audit::test_ui_continue_and_answer_routes_preserve_hermes_session_across_turns`
      — answer route doesn't pass the native session id on resume (`calls[1]["session"] is None`).
    - `test_plan_flow_and_folder_picker::test_propose_plan_and_1click_implement` — implement flow
      transitions a work item to READY when it is already READY (make idempotent).
    - `test_stage12_sse_and_inspector::test_trace_inspector_renders_metadata_and_payloads` — expects
      "Run #N Details" in `run_inspector.html`; restore heading or update test to new copy.
    - `test_stage8_acceptance::test_end_to_end_m1_user_loop_via_localhost_ui` — expects vault note
      path in dashboard HTML; memory view should list real notes from briefing.
10. **DONE — Docs** — `docs/ARCHITECTURE.md` covers the adapter layer, live output hub, telemetry,
    eval harness, vault search, and diff comments; `docs/DECISIONS.md` has one entry per decision
    (2026-11-09).
    Original brief: update `docs/ARCHITECTURE.md` (live output hub, factory, Claude adapter) and add
    a `docs/DECISIONS.md` entry per meaningful change.

## Deliberately NOT doing (agreed with user)

- **Gap #4 interactive PTY / xterm terminal** — a browser shell breaks "human-controlled, safe by
  default", and `pty` is unavailable on Windows. The terminal panel should show the existing
  read-only SSE test stream (`/work-items/{id}/test-stream`) instead.
- **Gap #7 Whisper voice** — AGENTS.md excludes voice in M1; Web Speech in Chrome is cloud-backed.
  Hide the 🎙 control behind a setting (default off) instead of building STT.

## Verifying UI

Browser tools may be unavailable; headless Chrome works:
run a server on a spare port with a copied DB (`TESSELLA_DATA_DIR`, `TESSELLA_DB_PATH`,
`uv run tessella serve --port 8791`), fetch `/`, inject `<base href>` and
`document.body.classList.add('light')`, then
`chrome.exe --headless=new --screenshot=out.png --window-size=1600,1000 file:///page.html`.

## Gotchas

- Files use CRLF. Python heredocs in Git Bash mangle `\n` escapes inside replacement strings —
  prefer the Edit tool for code containing escapes.
- `htmx-lite.js` is a custom minimal HTMX subset, not real HTMX.
- Never run `git merge/rebase/push`; `shell=False` everywhere; no new heavy deps.
