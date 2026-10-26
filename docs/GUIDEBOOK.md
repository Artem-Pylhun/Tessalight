# The Tessella Guidebook

Welcome to **Tessella**. This guidebook is organized into **five self-contained parts** so you can read it straight through or jump directly to the part you need:

1. **[Part 1 — Overall Architecture (Made Simple)](#part-1--overall-architecture-made-simple)**
2. **[Part 2 — Core Concepts (The Building Blocks)](#part-2--core-concepts-the-building-blocks)**
3. **[Part 3 — How It Works (Under the Hood)](#part-3--how-it-works-under-the-hood)**
4. **[Part 4 — User Flow from Beginning to End](#part-4--user-flow-from-beginning-to-end)**
5. **[Part 5 — Standalone Setup & Usage Guide](#part-5--standalone-setup--usage-guide)**

---

## Part 1 — Overall Architecture (Made Simple)

### What Problem Does Tessella Solve?

When you work solo across multiple projects (or come back to a project after a few days), three things usually go wrong with AI coding agents:

1. **Lost context**: You forget what branch was active, what was left unfinished, and why you made yesterday's design decisions.
2. **Branch chaos**: Running an AI agent directly in your main repo checkout leaves half-finished edits on `main` and prevents you from working on two tasks at once.
3. **Unchecked mutations**: Letting an AI directly edit your personal notes or task list creates messy, hallucinated files you did not ask for.

**Tessella sits between you, your Git repos, your Obsidian vault, and your coding agent.** It keeps your context organized and enforces one golden rule:

> [!IMPORTANT]
> **The AI can read context and work inside a sandboxed Git branch, but it can only *propose* notes, plans, and tasks. You click Approve before anything durable is saved.**

### The 4 Rooms of Tessella

Think of Tessella as a workshop with four clearly separated rooms:

```mermaid
flowchart LR
    You["You (Browser or CLI)"] --> Desk["1. Control Desk (FastAPI + CLI)"]
    Desk --> Brain["2. Operational Ledger (SQLite)"]
    Desk --> Sandbox["3. Code Sandbox (Git Worktrees)"]
    Desk --> Library["4. Long-Term Memory (Obsidian Vault)"]
```

| Room | What It Is | What Lives Inside | Who Can Change It? |
| :--- | :--- | :--- | :--- |
| **1. Control Desk** | Local web app (`127.0.0.1:8780`) + `tessella` CLI | Your dashboard, buttons, trace viewer, and approval queue ([`app/main.py`](../app/main.py), [`app/cli.py`](../app/cli.py)) | Only you on your local machine |
| **2. Operational Ledger** | Local SQLite file (`~/.tessella/tessella.db`) | Projects, work items, sessions, run history, tasks, and pending approvals ([`app/schema.sql`](../app/schema.sql)) | Tessella's Python services |
| **3. Code Sandbox** | Isolated Git Worktrees (`~/.tessella/worktrees/...`) | Separate folder + branch (`wi/1-my-feature`) for each coding task ([`app/services/worktrees.py`](../app/services/worktrees.py)) | Coding agent writes here; **your main repo folder stays untouched on `main`** |
| **4. Long-Term Memory** | Your Obsidian Vault (`$VAULT_ROOT`) | Clean Markdown notes (`Overview.md`, `Decisions.md`, `Findings.md`, `Handoffs/`) | **Strictly read-only** until you click **Approve** on a proposed note |

---

## Part 2 — Core Concepts (The Building Blocks)

You only need **eight concepts** to understand everything in Tessella:

### 1. Project & "Current Focus"

A **Project** links a Git repository (`$CODE_ROOT/my-app`) with a folder in your Obsidian vault (`Projects/MyApp`). Exactly **one** project is marked as **Focused** at any time — that is the project shown on your dashboard today.

### 2. Work Item

A **Work Item** is a single unit of work (like a lightweight ticket). It has a **kind** (`feature`, `bug`, `refactor`, `research`, or `docs`) and moves through a clear lifecycle:

- `BACKLOG` → `PLANNING` → `READY` → `IN_PROGRESS` → `READY_FOR_REVIEW` → `DONE` (or `ABANDONED`).
- If the agent needs an answer from you mid-task, it pauses in `BLOCKED_ON_USER` until you reply.
- **Human-only rule**: An AI agent can *never* mark a work item `DONE`. Only you can mark it `DONE` after reviewing and merging the code.

### 3. Git Worktree (Parallel Safe Coding)

Normally, a Git repository has one folder on disk, so switching branches interrupts whatever is in progress. Git has a built-in feature called **worktrees** that checks out a new branch (`wi/1-login-fix`) into a *separate sibling directory* sharing the same Git history.

- Your primary repo (`$CODE_ROOT/my-app`) stays clean on `main` 100% of the time.
- Coding work items (`feature`, `bug`, `refactor`) **must** run inside their own worktree folder.
- You can work on Feature A and Bug B in parallel without them ever stepping on each other's files.

### 4. Session vs. Run

This distinction makes multi-turn coding easy to follow:

- **Session** (`AgentSession`): The *ongoing conversation thread* for a work item (stores the agent's conversation ID so it remembers prior turns). Only **one** active coding session is allowed per work item.
- **Run**: A *single turn* inside that conversation (e.g., "Ask a question", "Continue coding", or "Generate handoff"). Every run records its token usage, duration, status, and step-by-step **Trace Events** so you can inspect exactly what happened.

### 5. Execution Modes

Every run operates in one of three strict permission levels:

- **`DETERMINISTIC`**: Pure Python code, zero AI involved (used for instant project briefings).
- **`READ_ONLY`**: AI can read your repo and Obsidian notes to answer questions or propose a plan (`ask`, `research`, `plan`). If it touches any file in Git, Tessella aborts and fails the run.
- **`WORKSPACE_WRITE`**: AI can edit code *only* inside the work item's isolated Git worktree (`continue`). Only **one** write run can execute in a worktree at a time.

### 6. Context Pack

Before an agent runs, Tessella's [`ContextPacker`](../app/services/context_packer.py) automatically bundles a compact briefing for the AI:

- Project info + current Git branch & uncommitted changes
- Work item goal + open tasks
- Relevant Obsidian notes (`Overview`, `Decisions`, `Findings`, and your latest `Handoff`)
- Automatic secret redaction (API keys/passwords are stripped out) and size-capping so prompts never blow up your token budget.

### 7. MCP Servers & The Approval Gate

**MCP (Model Context Protocol)** is how external CLI agents like Hermes call Tessella's tools. Tessella gives the agent two tiny local tool servers:

1. **`obsidian-mcp`** ([`app/mcp/obsidian_server.py`](../app/mcp/obsidian_server.py)): Read/search Markdown notes only. Has **zero** write tools.
2. **`companion-mcp`** ([`app/mcp/companion_server.py`](../app/mcp/companion_server.py)): Allows the agent to ask you a question (`ask_user`) or submit **Proposals** (`propose_plan`, `propose_task`, `propose_obsidian_note`, `propose_work_item`).

Every proposal lands in your **Approval Queue** as `PENDING`:

- For **Plans**, approving converts the numbered steps into tracked **Tasks** in SQLite.
- For **Obsidian Notes**, Tessella shows you a unified **Diff Preview** (and warns you if you edited the file in Obsidian in the meantime using a SHA-256 fingerprint check). You can edit the text right in the browser before clicking **Approve**.

### 8. Handoff & Portable Roots (`$CODE_ROOT` / `$VAULT_ROOT`)

- **Handoff**: When you finish working for the day, triggering a **Handoff** closes the active coding session and drafts a clean summary note (branch status, commits ahead of `main`, completed/open tasks, blockers, and next steps) into `Handoffs/` for your approval. Tomorrow, Tessella reads that handoff automatically to restore your mental state.
- **Portable Roots**: Instead of storing `F:\Code\my-app` (which breaks on another laptop), Tessella stores `$CODE_ROOT/my-app`. Each PC sets its own `CODE_ROOT` and `VAULT_ROOT` environment variables.

---

## Part 3 — How It Works (Under the Hood)

Here is what happens behind the scenes during the three main operations in Tessella:

```mermaid
sequenceDiagram
    actor User as You
    participant App as Tessella (Python)
    participant Queue as Background Worker
    participant Agent as Agent Adapter (Hermes / Noop)
    participant Vault as Obsidian Vault

    Note over User,Vault: 1. Morning Briefing (Instant, Zero AI)
    User->>App: Open Dashboard / Run Briefing
    App->>Vault: Read Overview, Decisions, Findings, Latest Handoff
    App-->>User: Show Git state + Active Work Items + Obsidian Context

    Note over User,Vault: 2. Coding Turn & Question Pause
    User->>App: Click "Continue Coding" on Feature #1
    App->>App: Create Git worktree (wi/1-feature) + CODING Session
    App->>Queue: Enqueue WORKSPACE_WRITE Run
    Queue->>Agent: Run inside worktree with Context Pack + MCP tools
    Agent-->>Queue: Emits Question or Plan Proposal
    Queue->>App: Save trace events + queue PENDING Approval

    Note over User,Vault: 3. Human Review & Safe Write
    User->>App: Inspect Diff / Edit Text -> Click "Approve"
    App->>Vault: Verify SHA-256 match -> Atomic write (.tmp + fsync + rename)
```

### How Tessella Protects Your Machine Automatically

You do not have to configure any security settings — these guardrails are always active:

- **No Auto-Git Disasters** ([`app/services/git_info.py`](../app/services/git_info.py)): `git merge`, `git rebase`, `git push`, `git reset --hard`, `git clean -f`, and `git branch -D` are blocked in code. All commands run with `shell=False` so user/file text is never interpreted by a shell.
- **Obsidian Path Jail** ([`app/services/obsidian.py`](../app/services/obsidian.py), [`app/services/obsidian_writer.py`](../app/services/obsidian_writer.py)): Tessella can only read or write `.md` files inside `$VAULT_ROOT`. Hidden folders (`.obsidian/`, `.git/`, `.trash/`), non-Markdown files, `../` path escapes, and symlinks pointing outside the vault are blocked.
- **Crash Recovery & Concurrency Cap** ([`app/services/worker.py`](../app/services/worker.py)): A background semaphore limits how many local model runs execute at once (default `2`), queuing extras cleanly. If your PC reboots mid-run, Tessella automatically marks interrupted runs as `FAILED` on startup so locks never stay stuck.
- **Localhost-Only Browser Protection** ([`app/main.py`](../app/main.py)): Bound strictly to `127.0.0.1:8780` with `Host`, `Origin`, and `SameSite=Strict` cookie checks so external websites open in your browser cannot trigger actions in Tessella.

---

## Part 4 — User Flow from Beginning to End

Follow this realistic end-to-end story to see how all the pieces fit together in daily life:

### Scene 1: Starting Your Morning (2 minutes)

1. You start Tessella (`uv run tessella serve`) and open `http://127.0.0.1:8780`.
2. In the left sidebar, you click **Focus** next to your project **Payment API**.
3. The **Briefing Panel** immediately shows:
   - Your primary repo is clean on `main`.
   - Your Obsidian `Overview.md` and Friday's `Handoff` note ("Finished Stripe webhook parser; next step is retry backoff").
   - Open tasks from last week.

### Scene 2: Researching & Planning (Read-Only)

1. Under **Recent Runs**, you select **Plan**, choose **Hermes** (or **Noop** when testing without an LLM), and type: *"Propose a 3-step plan to add exponential backoff to webhook retries."*
2. Tessella runs in `READ_ONLY` mode. The agent reads your repo and Obsidian `Decisions.md`, then submits a `propose_plan` proposal.
3. In the **Approval Queue**, you see the numbered 3-step plan. You click **Approve** — Tessella instantly creates 3 open tasks in your project backlog.

### Scene 3: Coding in an Isolated Worktree

1. Under **Work Items**, you add `"Webhook retry backoff"` (`feature`).
2. You click **`→ READY`**, then click **Continue Coding**.
3. Tessella automatically:
   - Creates branch `wi/1-webhook-retry-backoff` and isolated folder `~/.tessella/worktrees/payment-api/wi-1-webhook-retry-backoff`.
   - Starts a resumable `CODING` session inside that worktree (leaving your main repo untouched on `main`).
4. Mid-run, the agent asks: *"Should max retries default to 3 or 5?"*
   - The run pauses (`PAUSED_ON_USER`) and the work item shows `BLOCKED_ON_USER`.
   - You type `"Default to 5"` in the **Answer & Resume** box and hit Enter.
   - Tessella unblocks the work item (`IN_PROGRESS`) and resumes the **exact same agent session** with your answer.
5. You click **Inspect** on the run at any time to see token counts, duration, and every redacted trace step.

### Scene 4: Wrapping Up & Merging

1. At 5:30 PM, you click **Handoff** on the work item.
2. Tessella ends the active coding session and places a draft handoff note in your **Approval Queue** showing a diff preview of `Projects/PaymentAPI/Handoffs/20261025-173000-webhook-retry-backoff.md`.
3. You tweak one bullet point in the **Edit proposal content** box and click **Approve** — the Markdown file is now safely saved in your Obsidian vault.
4. Once you are happy with the code in the worktree, you move the work item to `READY_FOR_REVIEW`, run `git merge wi/1-webhook-retry-backoff` yourself in your terminal, and click **`→ DONE`** in Tessella.

---

## Part 5 — Standalone Setup & Usage Guide

### 1. Prerequisites

- **Python 3.12+** and **[`uv`](https://docs.astral.sh/uv/)** installed
- **Git** installed and available on `PATH`
- An **Obsidian vault** folder (or any plain folder of `.md` notes)
- *(Optional)* **Hermes CLI** (and optionally a local **Ollama** / OpenAI-compatible server) when you want live AI runs instead of the built-in `Noop` test adapter

---

### 2. First-Time Installation

Open PowerShell in the Tessella repository root:

```powershell
# 1. Install local Python environment and dependencies
uv sync

# 2. Set your portable code and Obsidian vault roots (add these to your PowerShell $PROFILE to persist)
$env:CODE_ROOT = "F:\Code"
$env:VAULT_ROOT = "F:\Obsidian\MyVault"

# 3. Initialize Tessella's local SQLite database & worktrees directory (~/.tessella)
uv run tessella init

# 4. Run diagnostics to confirm everything is healthy
uv run tessella doctor
```

> [!TIP]
> You can use Tessella immediately with **zero AI setup** (`--adapter noop`) to manage projects, briefings, worktrees, tasks, and deterministic Obsidian handoffs. When you are ready to connect Hermes + a local model, set the optional variables below.

#### Optional: Connecting Hermes CLI & Local LLM (e.g. Ollama)

```powershell
$env:TESSELLA_HERMES_BIN = "hermes"                        # Path or binary name for Hermes CLI
$env:TESSELLA_LLM_BASE_URL = "http://127.0.0.1:11434/v1"   # Optional local Ollama / vLLM / LM Studio URL
$env:TESSELLA_LLM_MODEL = "qwen2.5-coder:14b"              # Model identifier passed to Hermes
$env:TESSELLA_LLM_API_KEY = "local"                        # Optional if your local endpoint expects a key
$env:TESSELLA_MAX_CONCURRENT_RUNS = "2"                    # Max parallel runs in the worker queue
```

---

### 3. Registering Your First Project

> [!NOTE]
> In PowerShell, wrap `'$CODE_ROOT/...'` in **single quotes** so PowerShell passes the literal `$CODE_ROOT` string to Tessella instead of expanding it beforehand.

```powershell
# Make sure your Obsidian project subfolder exists if you want notes right away
New-Item -ItemType Directory -Force "$env:VAULT_ROOT\Projects\MyProject"

# Register and focus the project
uv run tessella project add "My Project" `
  --repo '$CODE_ROOT/MyProject' `
  --alias myproj `
  --obsidian "Projects/MyProject" `
  --branch main `
  --adapter noop `
  --focus
```

*(Change `--adapter noop` to `--adapter hermes` whenever Hermes CLI is installed on your machine.)*

---

### 4. Launching Tessella (Standalone Windows App or Browser)

To open Tessella as a **standalone chromeless Windows Desktop App window** (no browser tabs or URL bar; automatically stops the local server when you close the window):

```powershell
uv run tessella app
```

*(Or simply double-click **`Tessella.bat`** in File Explorer, or pin it to your Windows Start Menu / Taskbar!)*

If you prefer running it inside a regular browser tab instead:

```powershell
uv run tessella serve
```

Then open **`http://127.0.0.1:8780`** in your browser. Press `Ctrl+C` in PowerShell to stop the server cleanly.

---

### 5. Complete CLI Cheat Sheet

| Goal | Command |
| :--- | :--- |
| Launch standalone Windows Desktop App window | `uv run tessella app` *(or double-click `Tessella.bat`)* |
| Launch localhost server (`127.0.0.1:8780` only) | `uv run tessella serve` |
| Initialize `~/.tessella` database & folders | `uv run tessella init` |
| Check SQLite, Git, `agy`, `hermes` & roots | `uv run tessella doctor` |
| Register a project with Antigravity CLI (`agy`) | `uv run tessella project add "Name" --repo '$CODE_ROOT/dir' --obsidian "Projects/Name" --adapter antigravity --focus` |
| Switch an existing project's agent adapter | `uv run tessella project update <id-or-alias> --adapter antigravity` |
| List all projects (`*` = focused) | `uv run tessella project list` |
| Switch focused project | `uv run tessella project focus <id-or-alias>` |
| Create a work item | `uv run tessella work-item add "Fix login bug" --kind bug --description "Details"` |
| List work items for focused project | `uv run tessella work-item list` |
| Filter work items by status | `uv run tessella work-item list --status IN_PROGRESS` |
| Generate end-of-day handoff proposal | `uv run tessella handoff --work-item 1 --blockers "None" --next-steps "Write tests"` |
| Export portable project list for another PC | `uv run tessella project export -o projects.json` |
| Import portable project list on another PC | `uv run tessella project import projects.json --overwrite` |
| Run automated test & security checks | `uv run python scripts/check_quality.py` and `uv run pytest` |

---

### 6. Setting Up a Second PC (Laptop ↔ Desktop)

1. **On PC 1**: Export your project definitions once into your synced Obsidian vault (or Git):
   ```powershell
   uv run tessella project export -o "$env:VAULT_ROOT\Projects\tessella-manifest.json"
   ```
2. **Sync** your code via Git (`git push` / `git pull`) and your vault via Obsidian Sync / Syncthing / cloud drive.
3. **On PC 2**: Set `$env:CODE_ROOT` and `$env:VAULT_ROOT` to **PC 2's** local folders, then run:
   ```powershell
   uv sync
   uv run tessella init
   uv run tessella project import "$env:VAULT_ROOT\Projects\tessella-manifest.json" --overwrite
   uv run tessella doctor
   uv run tessella serve
   ```
   Your full project briefing and latest Obsidian handoff notes from PC 1 will appear immediately on PC 2.
