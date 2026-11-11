# Tessella: a local-first companion for coding agents

> Speaker deck source. The matching slides are in `docs/Tessella_Presentation.pptx`,
> built by `scripts/build_presentation.py`.
>
> Each agent topic uses the same three-part layout: **Concept**, then **How
> Tessella does it**, then **Status**. Status is one of ✅ Implemented,
> 🟡 Partial, or 🔜 Planned. The status labels are honest on purpose: the
> deck says where the app is strong and where it is still early.

---

## 1. Title

**Tessella: Project Companion**
Local-first, cost-free, human-controlled orchestration for coding agents
(Hermes CLI + Ollama, Antigravity CLI, with Claude Code planned).

---

## 2. The problem, and what Tessella is

- When you come back to a project after a break, you lose context: what
  branch, what was decided, what is half-done.
- Coding agents are powerful but risky. They can edit the wrong files,
  wander off-task, or work on the main checkout.
- **Tessella** is a local web cockpit (`127.0.0.1:8780`) that:
  1. restores project context deterministically (Git + Obsidian, zero LLM tokens),
  2. turns ideas into **work items → plans → tasks → isolated coding runs**,
  3. makes every agent *propose* while a human *decides*,
  4. keeps durable knowledge in **Obsidian**.

---

## 3. Product principles

| Principle | What it means in code |
|---|---|
| Local-first | SQLite + local CLIs + local Ollama. No cloud is required. |
| Cost-free | No paid APIs, no Docker services |
| Human-controlled | Agents only create *proposals*. Deterministic Python validates and executes them. |
| Safe by default | Read-only unless the workflow is `WORKSPACE_WRITE` inside a worktree |
| Simple | FastAPI + Jinja2 + HTMX, plain `sqlite3`, stdlib-first |
| Testable | 40+ pytest modules, including adversarial / path-escape tests |

---

## 4. Code structure

```text
app/
  main.py              FastAPI app, Host/Origin/cookie middleware
  config.py            Settings, $CODE_ROOT / $VAULT_ROOT expansion
  db.py, schema.sql    SQLite (WAL), append-only event triggers
  models.py            Dataclasses + enums (statuses, proposal types)
  agents/
    base.py            CodingAgentAdapter interface
    hermes.py          Hermes CLI adapter (Ollama), output parsers
    antigravity.py     Antigravity CLI adapter, ephemeral MCP plugin
    noop.py            Deterministic test adapter
  mcp/
    jsonrpc.py         Minimal stdio JSON-RPC MCP server
    obsidian_server.py Read-only, path-jailed vault tools
    companion_server.py Proposal-only tools (plan/task/note/ask_user)
  services/            Business logic: runs, worker, approvals, worktrees,
                       context_packer, briefing, handoffs, rules_sync, ...
  repositories/        SQL access layer
  api/                 Routes: projects, work_items, runs, approvals, tasks
  ui/                  Jinja2 templates, htmx-lite.js, SSE stream client
tests/                 pytest suite (temp Git repos + temp vaults)
docs/                  Brief, architecture, decisions, guides, this deck
```

---

## 5. System architecture and trust boundaries

```mermaid
flowchart TB
    subgraph UI["Local cockpit 127.0.0.1:8780"]
        W["Work items"]
        A["Approval queue"]
        I["Live run inspector (SSE)"]
    end
    subgraph Core["Deterministic Python core"]
        CP["ContextPacker"]
        RW["RunService + RunWorker"]
        AS["ApprovalService"]
        WS["WorktreeService"]
    end
    subgraph Agents["CodingAgentAdapter"]
        H["Hermes CLI + Ollama"]
        AG["Antigravity CLI"]
        CC["Claude Code (planned)"]
    end
    subgraph Data["Local state"]
        DB["SQLite: system of record"]
        WT["Git worktree per work item"]
        OV["Obsidian vault (path-jailed)"]
    end
    UI --> Core
    RW --> CP --> Agents
    Agents -- "proposals" --> AS
    Agents -- "file edits" --> WT
    AS -- "human approved" --> OV
    Core --> DB
```

The trust boundary works like this. Everything an LLM produces is **untrusted
until a human approves it**. Only deterministic Python writes to SQLite state,
Obsidian, or `main`.

---

## 6. Agent-to-agent workflow, in brief

```mermaid
sequenceDiagram
    participant H as Human
    participant T as Tessella (orchestrator)
    participant C as Coding agent (Hermes / agy)
    participant M as MCP servers (obsidian, companion)
    H->>T: Create work item, click "Propose plan"
    T->>C: Context pack + plan prompt (READ_ONLY)
    C->>M: read_note / search_notes
    C->>M: propose_plan(steps)
    M->>T: Approval row (PENDING)
    H->>T: Approve plan, which creates tasks
    T->>C: "Execute Task #N" (WORKSPACE_WRITE, worktree)
    C-->>T: Streamed output, file edits, questions
    T->>H: Diff, tests, ask_user questions
    H->>T: Answer / merge / reject
```

- Tessella is the **supervisor/orchestrator**. The CLI agent is the
  **worker**. MCP servers are its **tools**.
- Agents never talk to each other directly. All hand-offs go through
  Tessella's state (SQLite) and the human gate.

---

## 7. Agent architecture: loop, reasoning, planning, action, observation, state

| | |
|---|---|
| **Concept** | An agent runs a loop: *reason, then act (tool call), then observe the result, then update state*, until it is done. |
| **How Tessella does it** | Two loops are nested. **Inner loop:** the CLI agent (Hermes/agy) does its own reason/act/observe with tools. **Outer loop (ours):** `RunService.execute_with_adapter` does context pack → adapter run → parse output → record traces → create proposals → final status (`COMPLETED`, `PAUSED_ON_USER`, or `FAILED`). The human answer or approval starts the next turn. |
| **State** | `runs`, `trace_events`, `agent_sessions` (native session id for resume), `work_items` state machine, `tasks`. |
| **Status** | ✅ Outer loop and state. Inner loop is delegated to the CLI agent. |

---

## 8. MCP: server/client, tools, resources, prompts, authentication

| | |
|---|---|
| **Concept** | Model Context Protocol. A client (the agent) discovers and calls server-side tools, resources, and prompts over JSON-RPC. |
| **How Tessella does it** | Two of our own **stdio MCP servers** (`app/mcp/jsonrpc.py`). **obsidian-mcp** is read-only: `list_notes`, `read_note`, `search_notes`, `read_project_context`. **companion-mcp** is proposal-only: `propose_plan`, `propose_task`, `propose_work_item`, `propose_obsidian_note`, `ask_user`. The agent CLI is the MCP client. |
| **Resources / prompts** | Implemented in `app/mcp/jsonrpc.py`: `resources/list`, `resources/read`, `prompts/list`, `prompts/get`, next to `tools/list` and `tools/call`. |
| **Authentication** | There is no network surface: servers are spawned per run over stdio, and project/run ids are bound by CLI arguments or `TESSELLA_*` env. The companion server requires a per-run capability token (`TESSELLA_RUN_TOKEN`). The web UI uses a Host/Origin check plus an HttpOnly SameSite=Strict cookie. |
| **Hermes wiring** | `hermes chat` has **no per-run MCP flag** (verified with `hermes chat --help`). Hermes reads `mcp_servers:` from its `config.yaml` and expands `${VAR}` from the process environment. So `HermesAgentAdapter` exports the per-run `TESSELLA_PROJECT_ID / WORK_ITEM_ID / RUN_ID / DB_PATH / VAULT_ROOT / RUN_TOKEN`, and `python -m app.agents.hermes` prints the one-time `mcp_servers:` snippet (obsidian read-only, companion proposal-only). `TESSELLA_HERMES_MCP_FLAG` can name a flag for a Hermes build that has one; empty (the default) disables it. The adapter still strips a flag that Hermes rejects. |
| **Status** | ✅ Tools, resources, prompts. ✅ Antigravity and Claude wiring per run. 🟡 Hermes needs the one-time `config.yaml` registration; without it, plans still arrive through text parsing. |

---

## 9. Agent memory: short-term, long-term, episodic, context management

| | |
|---|---|
| **Short-term** | The prompt context pack for this run, plus the CLI's own session. Turns are resumed with `--resume` / `--conversation <native_session_id>`. |
| **Long-term** | The **Obsidian vault**: overview, decisions, findings, and handoff notes, written only after approval. **Rules sync** pushes approved decisions into `AGENTS.md` / `.cursorrules`. |
| **Episodic** | `trace_events` (every run step), `work_item_events` (an append-only log enforced by SQLite triggers), and handoff notes. |
| **Context management** | `ContextPacker` builds a **32 KB-capped, secret-redacted** pack: git state, work item, open tasks, up to 5 pinned files (8 KB each), and up to 6 vault notes. Content is trimmed deterministically when it is over budget. Resumed agy turns skip the full pack to save tokens. |
| **Status** | ✅ All four. 🔜 Semantic retrieval over the vault (it currently uses category/keyword selection). |

---

## 10. Agent planning: decomposition, ReAct, plan-and-execute, reflection, replanning

| | |
|---|---|
| **Task decomposition** | The `PLAN` workflow (read-only) asks for `propose_plan(steps)`. Once a human approves, each step becomes a **task**. |
| **Plan-and-execute** | "1-Click Implement Plan" runs all steps. "Run Step" executes **one task per run** and auto-commits after each step. |
| **ReAct** | Happens inside the CLI agent (tool calls interleaved with reasoning). |
| **Reflection / replanning** | `StepController` (`app/services/step_controller.py`) runs ACT → OBSERVE (scope guardrail + worktree tests) → DECIDE, feeds failures back as reflection, and after exhausted attempts queues a READ_ONLY `REPLAN` run. The **"Reflect & replan"** button (`POST /work-items/{id}/reflect`) runs the deterministic DECIDE step on the latest coding run + cached test result and, if it decides to replan, creates a **PENDING `propose_plan`** approval (`replan=true`). It never creates tasks itself; a human approves. Failing tests also offer "Ask agent to fix", and inline PR review comments are dispatched back as a new turn. |
| **Robustness** | Local models often ignore JSON tool formats. A **Markdown plan fallback parser** turns numbered or bulleted plans into a proposal. |
| **Status** | ✅ Decomposition, plan-execute, reflection and replanning (always human-triggered or human-approved, never automatic merges). |

---

## 11. Multi-agent systems: supervisor, orchestrator-worker, handoffs, collaboration

| | |
|---|---|
| **Pattern used** | **Orchestrator-worker with a human supervisor.** Tessella orchestrates and the adapters are workers. |
| **Parallelism** | `RunWorker` runs up to `max_concurrent_runs` (default 2) at once, across different work items. There is **one active write run per work item / directory**, enforced in SQL. |
| **Roles** | `RoleRouter` (`app/services/router.py`) maps workflows to planner / coder / reviewer roles. Typed **handoff packets** (`handoff_packets` table) record coder → reviewer transfers. |
| **Agent review** | **"Review diff with agent"** (`POST /work-items/{id}/agent-review`) enqueues a READ_ONLY reviewer run on the worker queue (never in the request thread). When it completes, the worker turns the findings into **inline PR line comments** that render in the diff view. Findings with unsafe paths are dropped. The reviewer can be any adapter (for example Claude reviewing Hermes's diff). |
| **Handoffs** | Per-work-item adapter choice, plus **handoff notes**: Obsidian summaries that let a different agent, or a human, pick up the work. |
| **Collaboration** | Indirect, through shared state (tasks, approvals, comments, notes, handoff packets). There is no free-form agent-to-agent chat. |
| **Status** | ✅ Orchestrator-worker, role routing, agent review via comments. |

---

## 12. Agent communication: A2A, message passing, task delegation

| | |
|---|---|
| **A2A protocol** | A small **A2A facade** exists (`app/api/routes_a2a.py`): `GET /.well-known/agent.json` (agent card) and `POST /a2a` with `tasks/send`, `tasks/get`, `tasks/cancel`. It sits behind the same localhost-only binding and Host/Origin checks, and creates ordinary queued runs. The workers themselves remain local CLIs. |
| **Message passing** | Structured messages flow as **proposals** (typed payloads), **questions** (`ask_user`, which moves the run to `PAUSED_ON_USER`), and **trace events**. |
| **Task delegation** | Tessella builds a prompt plus context pack for each task and delegates it to an adapter through the `CodingAgentAdapter.execute(AgentRunRequest)` contract. |
| **Status** | ✅ Message passing, delegation, local A2A facade. 🔜 Remote agents are not supported. |

---

## 13. Agent workflows: sequential, parallel, conditional, human-in-the-loop

| | |
|---|---|
| **Sequential** | Plan → approve → tasks → per-step runs → review → merge. |
| **Parallel** | A queued worker with a concurrency semaphore. Independent work items run side by side. **Research fan-out** (`POST /projects/{id}/research-fanout`) enqueues up to **3** READ_ONLY research runs with different angles; the worker bounds real concurrency by `max_concurrent_runs`. |
| **Declarative graph** | `app/services/workflow_graph.py` declares the graph INTAKE → PLAN → *human approval gate* → implement/verify loop → automated review → *human merge gate* → done. `GET /workflows/graph/{work_item_id}` renders the current node and gate status (`waiting for human` / `passed` / `closed`). |
| **Conditional** | The workflow type picks the mode: `ask`, `research`, and `plan` are READ_ONLY, while `continue` is WORKSPACE_WRITE. Item kind picks isolation: feature, bug, and refactor get a worktree, while research and docs are read-only. A question pauses the run. Failed tests offer a fix run. |
| **Human-in-the-loop** | Every plan, task, note, and merge needs a click. Only a human can set `DONE`. |
| **Status** | ✅ |

---

## 14. Agent runtime: persistence, checkpoints, retries, timeouts, durable execution

| | |
|---|---|
| **State persistence** | Everything is in SQLite (WAL). Runs, sessions, and traces survive restarts. |
| **Checkpoints** | A **Git commit per completed task step**, with 1-click *Undo last commit* and *Discard dirty*. |
| **Recovery** | On startup, stale `RUNNING` runs are marked `FAILED` and a guardrail trace is recorded. Paused sessions can be resumed with the native session id. |
| **Timeouts** | `run_timeout_seconds` (default 600) applies to Antigravity, Hermes, and Claude. A hung process is killed and the run fails with a timeout error. |
| **Retries** | Bounded automatic retries: `create_run(max_attempts=N)` (default 1). Only transient errors (timeouts, connection errors) are retried (`is_transient_error`); security, validation, and conflict errors never are. Each attempt is traced. |
| **Status** | ✅ Persistence, checkpoints, timeouts, bounded retries. 🟡 True durable resume of an interrupted run mid-turn (it is marked `FAILED` and can be re-run or resumed by session id). |

---

## 15. Agent security: prompt injection, tool permissions, sandboxing, isolation

| | |
|---|---|
| **Prompt injection** | Repo files and notes are framed as *untrusted data* in every pack. Agents can only **propose**, so injected instructions cannot directly mutate state, the vault, or `main`. |
| **Tool permissions** | MCP tools are read-only or proposal-only by design. `WORKSPACE_WRITE` is allowed only for feature, bug, and refactor items. |
| **Isolation** | One **Git worktree + branch** per coding item. A run is rejected if its working directory is inside the primary checkout. Tessella never merges, rebases, or pushes on its own. |
| **Sandboxing** | `subprocess` always uses `shell=False` with fixed argument arrays and validates identifiers against flag injection. Vault access goes through `Path.resolve()` jailing (no dotfiles, `.obsidian`, `.git`, or non-Markdown files). Secrets are redacted before traces are stored. |
| **Detection** | A READ_ONLY run compares `git status --porcelain` before and after. Any change triggers a `SecurityViolationError`. |
| **Status** | ✅ for Tessella's own writes. 🟡 The CLI agents' *own* shell/file tools are not OS-sandboxed (see gaps). |

---

## 16. Agent evaluation: success rate, trajectory, tool correctness, regression

| | |
|---|---|
| **Regression testing** | A large pytest suite with temp Git repos and vaults. It covers invalid transitions, duplicate approvals, path escapes, flag injection, and read-only violations. A `NoopAgentAdapter` makes it deterministic. |
| **Tool correctness** | Every proposal is schema-validated (`ApprovalService._validate_proposal_payload`). Parser unit tests cover messy local-model output. |
| **Per-run outcome** | Run status, test-runner pass/fail, and merge results. |
| **Task success rate / trajectory eval** | `EvalHarnessService` (`app/services/eval_harness.py`) enqueues eval cases as READ_ONLY runs (`POST /projects/{id}/evals/run`), the worker scores them on completion, and `GET /projects/{id}/evals` shows suite summaries. |
| **Status** | ✅ Regression and a basic eval harness. 🔜 A richer dashboard: plan acceptance rate and tests-green rate per model and adapter. |

---

## 17. Agent observability: tracing, OpenTelemetry, logs, tokens, latency, cost

| | |
|---|---|
| **Tracing** | Every run writes an ordered trace: `CONTEXT_PACK`, `ASSISTANT_TEXT`, `PROPOSAL`, `TOOL_RESULT`, `QUESTION`, `GUARDRAIL`, `ERROR`. Payloads are redacted and size-capped. |
| **Live view** | The **Run Inspector** streams agent output over SSE, with the trace timeline, prompt, working directory, and cancel button. |
| **Tokens / latency** | Prompt and completion tokens plus `duration_ms` are recorded per run. |
| **Cost** | $0 with local models. Token counts and an estimated cost (`estimate_cost_usd`, plus the Claude adapter's reported cost) are recorded per run. |
| **OpenTelemetry** | `TelemetryService` (`app/services/telemetry.py`) records hierarchical spans and exports **OTLP/JSON** per run (`GET /runs/{id}/spans`). Setting `TESSELLA_OTLP_ENDPOINT` pushes each finished run asynchronously; only loopback http(s) endpoints are accepted, and a failed push never fails a run. |
| **Status** | ✅ Local tracing, tokens, latency, cost estimate, OTLP export and push. 🔜 Per-model charts. |

---

## 18. How tasks are routed, and when files may be edited

| Work item / workflow | Mode | Where | May edit files? |
|---|---|---|---|
| ask / research / plan | READ_ONLY | primary repo | **No.** It is checked by git status before and after. |
| research / docs item | READ_ONLY | primary repo | No. It produces Obsidian note proposals. |
| feature / bug / refactor | WORKSPACE_WRITE | `.worktrees/<item>` | Yes, inside the worktree only |

How existing files are protected:

- The prompt rules say: *don't overwrite or delete existing code or tests
  unless asked, and for docs tasks touch only `.md` files.*
- **Pinned files** show the model the current content before it edits.
- Writes extracted by Tessella are path-jailed to the worktree.
- There is a commit per step plus Undo/Discard, and a human reviews the diff
  before the merge.

---

## 19. Hard parts to implement

1. **Unreliable tool calling from local models.** Ollama models mix JSON,
   fenced JSON, Markdown, and prose. This needed a multi-strategy parser plus
   a Markdown plan fallback.
2. **Live streaming without losing UI state.** SSE plus HTMX swaps were
   wiping the inspector and stream text. The fix was a custom `safeSwap` that
   preserves scroll position, `<details>` state, and stream buffers.
3. **Concurrency safety.** Only one write run per work item or directory is
   allowed, enforced with SQL checks inside `BEGIN IMMEDIATE` transactions,
   while the worker runs things in parallel.
4. **Git worktree lifecycle.** Create, sync with main, detect conflicts,
   resolve, merge on human request, then archive. None of it may run
   destructive commands automatically.
5. **Approval exactly-once semantics.** Atomic `PENDING` → `APPROVED` claim,
   re-validation of human edits, and vault drift detection (SHA-256).
6. **A state machine that is strict but humane.** The audit trail and
   agent-can't-set-DONE invariants had to stay, while humans can jump
   statuses in one click (multi-hop transitions).
7. **Adapter neutrality.** Hermes, agy, and Claude all have different
   flags, session models, and output formats behind one interface.
8. **Agent actions that never run in the request thread.** Agent review,
   research fan-out, and eval runs are only *enqueued* by their routes; the
   worker executes them and post-processes results (review findings become
   line comments, never writes).
9. **Hermes has no per-run MCP flag.** MCP servers had to be registered once in
   Hermes's `config.yaml` and parameterized per run through `${TESSELLA_*}`
   environment variables.

---

## 20. Known gaps (being worked on)

- **Hermes MCP needs one-time registration.** Hermes has no per-run MCP flag, so
  the obsidian/companion servers must be added to Hermes's `config.yaml`
  (`python -m app.agents.hermes` prints the snippet). The adapter exports the
  per-run `TESSELLA_*` env they use. Until registered, Hermes plans arrive
  through text parsing instead of `propose_plan` tool calls.
- **CLI agents run with auto-approve** (`--yolo`, `--dangerously-skip-permissions`).
  Their own tools are not OS-sandboxed. Tessella's guarantees are worktree
  isolation, post-run detection, and human review, not prevention at the OS
  level.
- **Retries are bounded and transient-only**, and an interrupted run is not
  resumed mid-turn.
- **Eval harness is basic**: no per-model dashboards yet.
- **Reflect & replan is deterministic**: it proposes a generic "diagnose and fix"
  step; richer replans still come from the READ_ONLY `REPLAN` run.
- **Agent review quality depends on the adapter**: findings are only accepted
  as JSON line comments, and malformed ones are dropped.

---

## 21. Roadmap

### A. Claude Code adapter (done)
- `app/agents/claude_code.py` implements `CodingAgentAdapter` with no schema,
  workflow, UI, or MCP tool changes: `claude -p` with
  `--output-format stream-json`, `--strict-mcp-config` (obsidian + companion
  only), `--permission-mode dontAsk`, per-mode tool allow-lists, and a
  budget cap. Default model is Haiku (cost-conscious); tokens and cost are
  recorded.
- It can act as the **reviewer agent**: choose it as the project adapter and use
  "Review diff with agent" on a Hermes-built diff.
- Remaining: trial it on real projects.

### B. Real-project trials with Obsidian
- Run 2–3 real repositories end-to-end: intake → plan → steps → merge →
  handoff note.
- Measure plan acceptance, step success, tests-green rate, and run time per
  adapter and model.
- Check that approved notes (decisions, findings, handoffs) really improve
  the next run's context, and adjust the packing budget and note selection.

### C. Obsidian knowledge reuse for new projects
- Done: `KnowledgeReuseService` searches cross-project vault knowledge and
  proposes starter notes for a new project through the approval gate
  (`routes_projects`).
- Next: optional local embeddings via Ollama, still with no cloud.

### D. Hardening
- Done: run timeouts, bounded retries, OTLP export/push, basic eval harness.
- Next: eval dashboards, OS-level sandboxing of CLI agents, mid-turn resume.

---

## Stack choices

- **Hermes stays the primary runtime.** It is local, free, and runs local
  models; Claude Code and Antigravity are optional adapters behind the same
  interface.
- **Paperclip is replaced by Tessella's own orchestrator**: the work-item state
  machine, the SQLite worker queue with a concurrency bound, the approval gate,
  and per-item worktrees.
- **Langfuse is replaced by our own tracing**: SQLite trace events and spans,
  the Run Inspector, and OTLP/JSON export and push.
- Both choices follow `AGENTS.md`, which excludes Docker, Paperclip, and
  Langfuse in M1 (local-first, cost-free). Because the OTLP output is standard,
  Langfuse ingestion stays possible later without changing the app.

---

## 22. Summary

- **Agents propose, humans decide, Python executes.**
- Every coding change happens in an isolated worktree, is traced, and can be
  undone.
- Obsidian becomes long-term project memory that compounds across projects.
- The app is adapter-neutral: local and free today, with Claude Code next.
