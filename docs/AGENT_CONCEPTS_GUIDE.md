# Agent engineering concepts, and how Tessella uses them

A study guide for the eleven course topics. Each chapter has three parts:

- **Theory**: the core idea, the vocabulary, and the common patterns.
- **In Tessella**: what we built, where it lives in the code, and where to see it in the UI.
- **Why this way**: the design choice, its trade-offs, and what is still missing.

Read it top to bottom once; afterwards each chapter stands alone.

---

## 0. The one idea behind everything

> **Agents propose. Humans decide. Python executes.**

Large language models are good at producing *plans and code*, but bad at being
*reliable executors*: they hallucinate, follow injected instructions, and can't
guarantee they will do the same thing twice. Deterministic code is the opposite:
it never improvises, and you can test it.

Tessella splits the work along that line:

| Who | Allowed to | Never allowed to |
|---|---|---|
| **Agent** (Hermes, Claude Code, Antigravity) | read context, reason, write code *inside its worktree*, call MCP tools that **propose** | write to Obsidian, change work-item status, merge, push, mark work DONE |
| **Human** | approve or reject every proposal, confirm merges, set DONE | — |
| **Python core** (FastAPI services) | validate proposals, perform approved side effects atomically, record everything | invent actions on its own |

Every chapter below is this principle applied to one topic.

### Stack choices in one paragraph

The course suggested **Hermes** (runtime), **Paperclip** (orchestrator) and **Langfuse**
(observability). Hermes is kept as the primary runtime because it is local and free.
Paperclip and Langfuse are server stacks; self-hosting Langfuse needs Docker, Postgres
and ClickHouse. `AGENTS.md` forbids Docker and paid services in M1, so their jobs are
done in-process: the orchestrator is Tessella's own work-item state machine + SQLite
worker queue + approval gate, and observability is Tessella's own SQLite spans + live
Run Inspector + OTLP export. Because the traces are standard OTLP, Langfuse can ingest
them later without code changes.

---

## 1. Agent architecture

### Theory

An **agent** is an LLM placed in a loop with tools and state:

```
while not done:
    thought  = model.reason(goal, state, observations)   # reasoning
    action   = model.choose_tool(thought)                # planning / action selection
    result   = environment.run(action)                   # action
    state    = update(state, result)                     # observation + state
```

Key parts:

- **Reasoning**: the model decides what to do next from the goal and what it has seen.
- **Planning**: breaking the goal into steps (chapter 4).
- **Action**: a tool call: read a file, run a command, call an API.
- **Observation**: the tool's result, fed back into the next step.
- **State management**: what persists between steps (conversation, files, database).
- **Termination**: when to stop: goal reached, budget spent, or a human needed.

A useful distinction: **agentic loop** (the model drives control flow) vs.
**workflow** (code drives control flow and calls the model at fixed points).
Production systems usually mix both.

### In Tessella

There are **two nested loops**:

1. **Inner loop (the agent's)**: the CLI agent (Hermes, Claude Code, Antigravity) runs
   its own reason → tool call → observe loop inside one run. We don't reimplement it;
   we put it in a controlled environment.
2. **Outer loop (ours)**: `RunService.execute_with_adapter` (`app/services/runs.py`) runs
   the deterministic steps around it:
   1. build a context pack (`ContextPacker.build_context_pack`, `app/services/context_packer.py`)
   2. execute through the adapter (`CodingAgentAdapter.execute`, `app/agents/base.py`)
   3. stream and redact output (`app/services/live_output.py`)
   4. parse output into trace events and typed proposals
   5. finish with a status: `COMPLETED`, `PAUSED_ON_USER` (agent asked a question) or `FAILED`
   6. a **human gate** decides what happens next.

**State** lives in SQLite (`app/schema.sql`): `projects`, `work_items` (a state machine),
`runs`, `trace_events`, `agent_sessions` (native session id for resume), `tasks`,
`approvals`. The work-item state machine (`app/services/work_items.py`) is:
`BACKLOG → PLANNING → READY → IN_PROGRESS ↔ BLOCKED_ON_USER → READY_FOR_REVIEW → DONE`
(or `ABANDONED`). Agents can't set `DONE`.

**Adapter pattern**: every runtime sits behind `CodingAgentAdapter`. The factory
(`app/agents/factory.py`) picks Hermes, Claude Code, Antigravity or Noop. The workflows,
schema, UI and MCP tools never change when a new runtime is added.

**In the UI**: Workstation → each card is one work item; the stepper shows its state.

### Why this way

Letting the CLI own the inner loop means we get each vendor's best tool-use behaviour for
free; owning the outer loop means *we* control context, isolation, recording and
approval. The cost: we can only observe the inner loop through its output stream, not
step through it.

---

## 2. MCP (Model Context Protocol)

### Theory

MCP is an open protocol that standardises how an AI application (the **client**,
embedded in the agent) talks to external capabilities (**servers**). It uses JSON-RPC
over **stdio** (local subprocess) or **HTTP/SSE** (remote).

A server exposes three primitive types:

| Primitive | Controlled by | Example |
|---|---|---|
| **Tools** | the model decides to call them | `search_notes(query)` |
| **Resources** | the application attaches them as context | a file, a note, a DB row |
| **Prompts** | the user picks them | a "summarise this project" template |

Lifecycle: `initialize` → capability negotiation → `tools/list`, `resources/list`,
`prompts/list` → `tools/call` etc.

**Authentication**: remote servers use OAuth 2.1-style tokens; local stdio servers rely
on process isolation (only the parent process can talk to them).

The security insight: **an MCP tool is a capability grant**. What a tool *can* do is what
the model can do. Design tools narrowly.

### In Tessella

Two of our own stdio servers, built on a small JSON-RPC core (`app/mcp/jsonrpc.py`,
which handles `tools/*`, `resources/*` and `prompts/*`):

- **`tessella-obsidian`** (`app/mcp/obsidian_server.py`): **read-only**.
  `list_notes`, `read_note`, `search_notes`, `read_project_context`. Every path goes
  through the vault jail (`resolve_safe_markdown_path`, `app/services/obsidian.py`): no
  dotfiles, no `.obsidian/`, `.git/`, `.trash/`, Markdown only.
- **`tessella-companion`** (`app/mcp/companion_server.py`): **propose-only**.
  `propose_plan`, `propose_task`, `propose_work_item`, `propose_obsidian_note`,
  `ask_user`. Each call creates a `PENDING` approval; nothing is executed.

**Authentication by construction**: servers are spawned per run over stdio, with the
project and run ids bound as command-line arguments, so an agent cannot point a server
at another project, and there is no network port.

**Wiring per runtime**: Claude Code and Antigravity get the servers per run
(`--mcp-config` / `--strict-mcp-config`). Hermes has no per-run flag, so its servers are
registered once in Hermes's `config.yaml` (`uv run python -m app.agents.hermes` prints the
snippet) and the adapter exports the per-run `TESSELLA_*` environment they read.

**In the UI**: sidebar → Runtime Status shows both servers and their transport (`stdio`).

### Why this way

Splitting "read" and "propose" into two servers means the most dangerous thing an agent
can do through MCP is *ask*. Proposals are validated by Python (`_validate_proposal_payload`,
`app/services/approvals.py`) before a human ever sees them.

---

## 3. Agent memory

### Theory

LLMs are stateless; everything they "remember" must be put back into the context
window. Memory types borrowed from cognitive science:

| Type | Meaning | Typical implementation |
|---|---|---|
| **Short-term / working** | the current conversation and scratchpad | the context window, session history |
| **Long-term semantic** | durable facts and knowledge | a knowledge base, vector store, notes |
| **Episodic** | what happened, when, in which order | event logs, run transcripts, summaries |
| **Procedural** | how to do things | rules files, skills, system prompts |

**Context management** is the engineering problem of choosing *what* goes into a
limited window: retrieval, ranking, summarisation, truncation, and keeping untrusted
text clearly marked as data.

### In Tessella

- **Short-term**: the run's **context pack** plus the CLI's own session. Each turn is
  resumed with the agent's native session id (`agent_sessions` table; Hermes `--resume`),
  so the agent keeps its conversation across a pause for a human answer.
- **Long-term**: the **Obsidian vault**: Overview, Decisions, Findings and handoff
  notes per project. Agents can only *propose* a note; it is written after approval with
  an atomic write (temp file → flush → rename) and a SHA-256 drift check.
- **Episodic**: `trace_events` (every step of every run), `work_item_events` (append-only,
  enforced by SQLite triggers), and **handoff notes** that summarise a session for the
  next agent or person.
- **Procedural**: approved decisions can be synced into `AGENTS.md` / `.cursorrules`
  ("Sync Decisions"), so IDE agents follow the same rules.
- **Context management**: `ContextPacker` (`app/services/context_packer.py`) builds a
  capped, **secret-redacted** pack: git state, the work item, open tasks, pinned files,
  relevant vault notes, open review comments. It is trimmed deterministically when it
  exceeds the byte/token budget, and repo/vault content is framed as **untrusted data**.
- **Search**: vault notes are indexed with SQLite FTS5; the Memory tab searches live
  (`GET /projects/{id}/notes/search`).
- **Cross-project reuse**: `KnowledgeReuseService` (`app/services/knowledge_reuse.py`)
  proposes starter notes for a new project from approved knowledge in earlier ones
  (sidebar → Seed from Vault).

**In the UI**: Obsidian Memory tab (cards + search), the note inspector with its
"Untrusted content boundary" label.

### Why this way

A human-curated vault is slower to grow than an auto-written vector store, but it never
fills up with hallucinated "facts", and you can read and edit it yourself. Retrieval is
keyword/FTS today; local embeddings via Ollama are the planned next step.

---

## 4. Agent planning

### Theory

- **Task decomposition**: split a goal into smaller, verifiable steps.
- **ReAct** (Reason + Act): interleave a reasoning trace with tool calls and
  observations, step by step. Good for exploration; can wander.
- **Plan-and-execute**: first produce a full plan, then execute steps (often with a
  cheaper executor). More predictable; can go stale if the world changes.
- **Reflection**: the agent (or a critic) evaluates its own result and writes down what
  went wrong.
- **Replanning**: produce a new plan when observations contradict the old one, e.g.
  failing tests.

### In Tessella

- **Decomposition + plan-and-execute**: the `PLAN` workflow runs **read-only** and asks
  the agent to call `propose_plan(steps)`. A human approves the plan; each step becomes a
  **task**. "Implement" runs the steps; each step is its own run and ends with a commit.
- **ReAct** happens inside the CLI agent during each run.
- **Robust parsing**: local models often return Markdown or prose instead of JSON tool
  calls, so a multi-strategy parser plus a Markdown plan fallback turns numbered or
  bulleted plans into a proposal.
- **Reflection and replanning**: `StepController` (`app/services/step_controller.py`)
  implements **act → observe → decide**: it looks at the latest run and test result and,
  when the step failed, `reflect_and_propose` creates a **pending replan proposal**.
  Triggered by "Reflect & replan" on a card (`POST /work-items/{id}/reflect`,
  `app/api/routes_agentic.py`). The new plan still needs approval.

**In the UI**: Workstation card → Plan → approve on the card → Implement → Run tests →
Reflect & replan.

### Why this way

Plan-and-execute with a human checkpoint fits coding work: you review *intent* before
any file changes, and each step is small enough to review and undo. Reflection is
deterministic today (it proposes a "diagnose and fix" step); richer replans come from a
read-only replan run.

---

## 5. Multi-agent systems

### Theory

Patterns for several agents working together:

- **Supervisor**: one agent (or a human) assigns work and checks results.
- **Orchestrator-worker**: a coordinator splits work, workers execute in parallel,
  the coordinator merges results.
- **Role specialisation**: planner, coder, reviewer, tester, each with its own prompt,
  tools or model.
- **Handoffs**: passing control and context from one agent to another.
- **Collaboration**: agents share state (a blackboard) or talk directly.

The main risks: agents amplifying each other's errors, unclear ownership, and cost.

### In Tessella

- **Orchestrator-worker with a human supervisor**: Tessella orchestrates, adapters are
  workers, and the human is the supervisor. `RunWorker` (`app/services/worker.py`) runs
  up to `max_concurrent_runs` (default 2) at once, with **one write run per work item**
  enforced in SQL.
- **Roles**: `RoleRouter` (`app/services/router.py`) maps `planner`, `coder` and
  `reviewer` roles to adapters.
- **Agent review**: "Review diff with agent" (`POST /work-items/{id}/agent-review`)
  enqueues a **read-only reviewer** run on the coder's diff. Its findings come back only
  as **line comments** on the diff; malformed or unsafe ones are dropped.
- **Handoffs**: `HandoffPacketService` creates structured handoff packets, and handoff
  notes in Obsidian let another agent or person continue.
- **Collaboration** is indirect, through shared state (tasks, approvals, comments, notes).

**In the UI**: card actions (Review diff with agent), the diff view's pinned comments,
the Approval Gate.

### Why this way

Agents never talk to each other directly, so one agent can't instruct another to do
something unsafe; everything passes through typed proposals and comments that Python
validates and a human can see.

---

## 6. Agent communication

### Theory

- **Message passing**: agents exchange structured messages (not free text) with a schema.
- **Task delegation**: one agent hands a task to another and later collects the result.
- **A2A (Agent-to-Agent Protocol)**: an open protocol for agents built by different
  vendors. An agent publishes an **Agent Card** (`/.well-known/agent.json`) describing its
  skills; others send **tasks** over JSON-RPC and track their lifecycle
  (`submitted → working → input-required → completed/failed`).
- **MCP vs. A2A**: MCP connects an agent to *tools*; A2A connects an agent to *other
  agents*.

### In Tessella

- **Typed messages**: agents communicate through **proposals** (schema-validated
  payloads), **questions** (`ask_user` moves the run to `PAUSED_ON_USER`, which maps to
  A2A's *input-required*), and **trace events**.
- **Delegation**: Tessella builds a prompt and context pack per task and delegates
  through the `CodingAgentAdapter.execute(AgentRunRequest)` contract.
- **A2A facade**: `app/api/routes_a2a.py` publishes an Agent Card at
  `/.well-known/agent.json` and accepts JSON-RPC at `POST /a2a`, mapping A2A tasks onto
  Tessella runs. It is **localhost only**, under the same Host/Origin checks as the UI.

### Why this way

The workers are local CLIs, so internal communication doesn't need a network protocol.
The A2A facade exists so *external* agents can delegate work to Tessella in a standard
way, without opening anything beyond 127.0.0.1.

---

## 7. Agent workflows

### Theory

- **Sequential**: step B runs after step A.
- **Parallel (fan-out / fan-in)**: independent steps run at the same time, results merged.
- **Conditional (routing)**: the next step depends on a classification or a result.
- **Human-in-the-loop (HITL)**: the workflow pauses at a **gate** until a person approves,
  edits or rejects.
- Often expressed as a **graph** of nodes and edges, with gates as special nodes.

### In Tessella

- **Sequential**: plan → approve → tasks → per-step runs → review → merge → handoff.
- **Parallel**: "Research fan-out" (`POST /projects/{id}/research-fanout`) enqueues up to
  **3 read-only** research runs; the worker's concurrency bound limits them.
- **Conditional**: the workflow picks the mode (`ask`, `research`, `plan` are
  `READ_ONLY`; `continue` is `WORKSPACE_WRITE`), and the item kind picks isolation
  (feature, bug, refactor get a worktree; research and docs are read-only). A question
  pauses the run; failing tests offer a fix run.
- **Human-in-the-loop**: every plan, note, task and merge needs a click; only a human can
  set `DONE`. The card shows the gate inline (Approve / Reject).
- **Graph**: `WorkflowGraphService` (`app/services/workflow_graph.py`) describes the
  workflow as nodes with HITL gates and reports the current node
  (`GET /workflows/graph/{work_item_id}`).

**In the UI**: the card's stepper and its single next-step button make the workflow
visible; the Approval Gate lists every pending gate.

---

## 8. Agent runtime

### Theory

Long-running agent work needs the same guarantees as any distributed job:

- **State persistence**: state survives a crash or restart.
- **Checkpoints**: known-good points you can resume from or roll back to.
- **Retries**: re-run transient failures, with limits.
- **Timeouts**: stop runaway work.
- **Durable execution**: a workflow continues correctly after interruptions
  (Temporal-style engines are the extreme version).
- **Idempotency**: running a step twice must not do the side effect twice.

### In Tessella

- **Persistence**: SQLite in WAL mode is the system of record; runs, sessions, traces and
  approvals survive restarts.
- **Checkpoints**: a **Git commit per completed task step**, with one-click *Undo last
  commit* and *Discard dirty*.
- **Recovery**: on startup `recover_stale_runs` (`app/services/runs.py`) marks runs stuck
  in `RUNNING` as `FAILED` and records a guardrail trace; paused sessions resume by
  native session id.
- **Timeouts**: every adapter has a run timeout; Popen-based adapters are registered in
  a process registry (`app/services/process_registry.py`) so a run can be cancelled or
  killed on timeout.
- **Retries**: bounded via `max_attempts`, transient failures only.
- **Exactly-once side effects**: approvals are claimed atomically (`PENDING → APPROVED`
  inside one `BEGIN IMMEDIATE` transaction); a duplicate click does nothing.
- **Background execution**: the worker queue runs agent work off the request thread,
  so the UI never blocks.

### Why this way / limits

SQLite + Git give durability with no extra services. What's missing is true mid-turn
resume: an interrupted run is marked failed and re-run, not continued from the middle.

---

## 9. Agent security

### Theory

- **Prompt injection**: instructions hidden in data the model reads (a README, a web
  page, a note) hijack its behaviour. *Indirect* injection, through tools and files, is
  the common case for coding agents.
- **Tool permissions / least privilege**: give the agent only the tools and scopes it
  needs for this task.
- **Sandboxing**: run the agent's actions somewhere they can't cause damage
  (containers, VMs, restricted filesystems).
- **Isolation**: separate workspaces per task so one task can't affect another.
- **Defence in depth**: assume the model *will* be fooled; make sure the damage is
  bounded and visible.

### In Tessella

- **Prompt injection**: repo files and notes are framed as **untrusted data** in every
  context pack, and agents can only *propose*, so injected instructions can't directly
  change state, the vault or `main`.
- **Least privilege**: MCP tools are read-only or propose-only. `WORKSPACE_WRITE` mode is
  only possible for feature, bug and refactor items. The Claude adapter runs with
  `--permission-mode dontAsk`, a per-mode tool list, a Bash allowlist and an explicit deny
  list (push, merge, rebase, reset, clean, branch -d, checkout, switch).
- **Isolation**: each coding item gets its own **Git worktree and branch**; a run whose
  working directory is inside the primary checkout is rejected. Tessella never merges,
  rebases or pushes by itself.
- **Detection**: a `READ_ONLY` run compares `git status --porcelain` before and after; any
  change raises `SecurityViolationError`.
- **Safe execution**: every subprocess uses `shell=False` with fixed argument arrays;
  identifiers are validated against flag injection; vault paths are jailed with
  `Path.resolve()`; secrets are redacted before traces or notes are stored.
- **Web surface**: the UI binds to `127.0.0.1:8780`, validates `Host` and `Origin` on every
  POST, and uses an HttpOnly, SameSite=Strict cookie. Redirect targets (`return_to`) only
  accept local paths.

### Limits

The CLI agents' *own* shell and file tools are not sandboxed by the operating system.
Tessella's guarantees come from isolation, detection and human review, not OS-level
prevention.

---

## 10. Agent evaluation

### Theory

- **Task success rate**: did the agent achieve the goal? (pass/fail per task)
- **Trajectory evaluation**: was the *path* reasonable: right tools, right order, no
  wasted steps?
- **Tool correctness**: were tool calls well-formed, with valid arguments?
- **Regression testing**: a fixed suite run on every change, so improvements in one
  place don't break another.
- **LLM-as-judge vs. deterministic checks**: deterministic checks (tests pass, schema
  valid) are cheap and reliable; model judges cover fuzzy quality.

### In Tessella

- **Regression testing**: 254 pytest tests with temporary Git repos and vaults. They
  cover invalid transitions, duplicate approvals, path escapes, flag injection, read-only
  violations, adapter streaming and the UI routes. The `NoopAgentAdapter` makes runs
  deterministic in tests.
- **Tool correctness**: every proposal is schema-validated before it is stored
  (`_validate_proposal_payload`); parser unit tests cover messy local-model output.
- **Task success / eval harness**: `app/services/eval_harness.py` defines a small
  built-in suite. "Run suite" (`POST /projects/{id}/evals/run`) enqueues the cases as
  read-only runs through the worker; the worker scores them into `eval_runs`, and the
  Eval Harness Suite tab shows the results per case and adapter.
- **Trajectory data**: every run's trace (tool calls, proposals, guardrails) is stored,
  so trajectories can be inspected in the Run Inspector.

### Limits

No per-model dashboards or automated trajectory scoring yet; the data to build them is
already recorded.

---

## 11. Agent observability

### Theory

- **Distributed tracing**: a **trace** is one request end to end; it is made of
  **spans** (timed operations with a parent, a kind and attributes).
- **OpenTelemetry (OTel)**: the vendor-neutral standard for traces, metrics and logs;
  **OTLP** is its wire format. GenAI semantic conventions add attributes for model,
  tokens and cost.
- **What to watch for agents**: token usage, latency (P50/P95), cost per run, error and
  success rates, tool-call counts, and the full input/output for debugging.
- **Logs vs. traces**: logs are lines; traces show *structure* and *timing*.

### In Tessella

- **Traces and spans**: every run writes ordered `trace_events`
  (`CONTEXT_PACK`, `ASSISTANT_TEXT`, `PROPOSAL`, `TOOL_RESULT`, `QUESTION`, `GUARDRAIL`,
  `ERROR`) and spans (`agent.run`, `context.pack`, `adapter.execute`, …). Payloads are
  redacted and size-capped.
- **Live view**: output streams over SSE (`/runs/{id}/stream`) from a per-run, bounded,
  redacted buffer (`app/services/live_output.py`) that late viewers can replay.
- **Metrics**: the Runs view shows total runs, success rate, P50/P95 latency, input/output
  tokens and cost. The Claude adapter records exact `total_cost_usd`; local models cost $0.
- **OpenTelemetry**: `export_otlp_json` (`app/services/telemetry.py`) exports any run as
  OTLP JSON (`GET /runs/{id}/spans.json`). Optional push: set `TESSELLA_OTLP_ENDPOINT`
  (loopback only, e.g. `http://127.0.0.1:4318/v1/traces`) and each finished run is POSTed
  in the background (`push_run_trace_async`); failures are logged, never fatal.

**In the UI**: Agent Runs & Traces → KPI row, run table, span waterfall, Export OTLP JSON.

### Why this way

Own tracing keeps everything local and free; OTLP output means any OTel tool, including
Langfuse, can consume it later.

---

## Glossary

| Term | Meaning in Tessella |
|---|---|
| Adapter | A class implementing `CodingAgentAdapter` that runs one agent CLI |
| Approval / gate | A `PENDING` proposal waiting for a human decision |
| Context pack | The redacted, size-capped bundle of project context sent with a run |
| Proposal | A typed change request created by an agent through MCP |
| Run | One execution of an agent for a workflow (`ask`, `plan`, `continue`, …) |
| Work item | A unit of work with a status, optional worktree and tasks |
| Worktree | An isolated Git checkout + branch for one coding item |
| `READ_ONLY` / `WORKSPACE_WRITE` | Execution modes; only the second may change files |

## Where to read more in the repo

- `AGENTS.md`: the binding rules.
- `docs/ARCHITECTURE.md`: structure and data flow.
- `docs/DECISIONS.md`: why each major choice was made.
- `docs/PRESENTATION.md`: the slide-by-slide source text.
- `docs/DEMO_VIDEO_SCRIPT.md`: how to show all of this live.
