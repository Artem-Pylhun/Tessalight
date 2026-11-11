# Tessella demo video: shot-by-shot script

Target length: 8–10 minutes. Runtime: **Hermes** on a local Ollama model.
Demo project: a fresh, tiny repo, e.g. `todo-cli` (Python, one `todo.py`, one
`tests/test_todo.py`, a README). Keep it small so runs finish in about a minute.

## Before recording

- [ ] `git init todo-cli`, add the starter files, and make one commit on `main`.
- [ ] Create an Obsidian folder `Projects/TodoCli/` with a short `Overview.md`.
- [ ] Ollama is running, `hermes` is on PATH, and `uv run tessella doctor` is green.
- [ ] Register the project: `uv run tessella project add "Todo CLI" --repo <path> --obsidian "Projects/TodoCli" --adapter hermes --focus`.
- [ ] Start the app with `uv run tessella app` (or `serve`), using the light theme for readability.
- [ ] Optional: pre-warm the model with one throwaway `ask` run so the first take isn't slow.
- [ ] Record at 1600×1000 or larger and hide the bookmarks bar.

Topic tags in brackets map each scene to the course syllabus.

---

### Scene 1: Intro (0:00–0:40)
**Show:** the Workstation with no work items yet, the sidebar runtime card
(Hermes CLI, the two MCP servers marked stdio), and the `LOCAL` badge.
**Say:** "Tessella is a local-first companion for coding agents. Agents
propose; deterministic Python validates; I approve. Everything runs on my
machine: Hermes on a local model, SQLite, and Obsidian as long-term memory."
[Agent architecture, Security]

### Scene 2: Memory and context (0:40–1:30)
**Show:** the Obsidian Memory tab, then type `todo` in the search box to show
live results, and open a note in the inspector.
**Say:** "Long-term memory lives in my vault. Tessella reads it through a
path-jailed, read-only MCP server and packs relevant notes into each run's
context, with secrets redacted and a fixed budget."
Optional: click **Seed from Vault** to show cross-project knowledge reuse.
[Agent memory, MCP]

### Scene 3: Create a work item and plan it (1:30–2:45)
**Do:** **New Work Item**, kind `feature`, title "Add `done` command that marks a
todo complete". Then click the card's next step, **Plan**.
**Show:** the run streaming live in the inspector, with tokens appearing as
Hermes reasons and calls tools.
**Say:** "Planning is read-only. Hermes calls the `propose_plan` MCP tool;
it can't change anything itself. The run is checked with git status before and
after, so any write would be caught."
[Planning: decomposition, MCP tools, Security, Observability]

### Scene 4: Human approval (2:45–3:30)
**Show:** the plan approval inline on the card (steps listed). Approve it.
**Say:** "Every plan, note and merge goes through this gate. Approval is
exactly-once and re-validated. Approved steps become tasks."
[Workflows: human-in-the-loop]

### Scene 5: Implement in an isolated worktree (3:30–5:00)
**Do:** the card's next step, **Implement**.
**Show:** the worktree branch `wi/<n>-...` on the card, live output, and the
step-by-step progress (a commit per step).
**Say:** "Coding happens in a dedicated Git worktree and branch, never in my
main checkout. Each completed step is a commit, which acts as a checkpoint I
can undo. The worker queue runs it in the background with timeouts and
retries."
[Runtime: checkpoints, timeouts, retries, durable execution; Security: isolation]

### Scene 6: Verify, reflect and replan (5:00–6:00)
**Do:** **Run tests** (the stream shows pytest output). If they fail, click
**Reflect & replan** and show the new plan proposal waiting for approval.
**Say:** "This is the act, observe, decide loop: tests are the observation,
and reflection can propose a revised plan, which still needs my approval."
[Planning: ReAct, reflection, replanning]

### Scene 7: Multi-agent review (6:00–7:00)
**Do:** open the diff, click **Review diff with agent**, then show the reviewer's
line comments pinned in the diff. Add one comment of your own on a line.
**Say:** "A second agent in a reviewer role reviews the coder's diff and can
only leave comments. My open comments are fed into the next agent turn."
Optionally show the **research fan-out** running 2–3 read-only research runs in parallel.
[Multi-agent: orchestrator-worker, reviewer, handoffs; Workflows: parallel]

### Scene 8: Review, merge and handoff (7:00–8:00)
**Do:** **Move to review**, then **Confirm merged → Done**, and approve the handoff
note proposal so it's written to Obsidian.
**Say:** "Tessella never merges or pushes by itself, and only a human can mark
work done. The handoff note becomes episodic memory for the next session or
the next agent."
[Workflows, Memory: episodic, Agent handoffs]

### Scene 9: Observability and evaluation (8:00–9:15)
**Show:** Agent Runs & Traces with the KPIs (success rate, P50/P95 latency,
tokens, cost), then select the run and show the span waterfall, then
**Export OTLP JSON**, then the **Eval Harness Suite** tab and **Run suite**.
**Say:** "Every run is traced as OpenTelemetry-compatible spans. I can export
OTLP or push it to a local collector. The eval suite tracks task success
across adapters and models for regression testing."
[Observability, Evaluation]

### Scene 10: Wrap-up (9:15–9:45)
**Show:** the adapter dropdown (Hermes, Claude Code, Antigravity, Noop).
**Say:** "The runtime sits behind one adapter interface, so Hermes, Claude
Code and others are interchangeable without touching workflows, schema or UI.
There's also an A2A endpoint for agent-to-agent task delegation. Agents
propose, humans decide, Python executes."
[Agent communication: A2A, Architecture]

---

## Tips

- Local models are slow: speed up long waits 2–4× in editing rather than cutting
  them, so viewers can see that streaming is live.
- If Hermes emits a messy plan, that's fine: say "local models often ignore
  JSON formats, so Tessella has a fallback parser". It's one of the hard
  parts on the slides.
- Keep the terminal hidden. Everything should be shown in the UI.
