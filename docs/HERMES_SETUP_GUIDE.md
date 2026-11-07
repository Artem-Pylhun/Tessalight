# Hermes CLI Setup & Integration Guide

This guide provides step-by-step instructions for installing, configuring, and verifying **Hermes CLI** as a local, cost-free coding agent in **Tessella**.

---

## 1. Overview & Architecture

Hermes CLI (developed by Nous Research) is a lightweight, open-source coding agent designed to run with local open-weights LLMs via OpenAI-compatible endpoints (Ollama, vLLM, llama.cpp, LM Studio).

In Tessella, Hermes runs under the [`HermesAgentAdapter`](../app/agents/hermes.py):

```
┌─────────────────────────────────────────────────────────────┐
│                       Tessella Core                         │
│                                                             │
│   [WorktreeService] ──► Isolated Git branch in worktree     │
│   [RunService]      ──► Manages turns, tokens & state       │
│   [ApprovalService] ──► Human gate for plans, notes & tasks │
└──────────────────────────────┬──────────────────────────────┘
                               │
                Spawns subprocess (shell=False)
                with ephemeral MCP configuration
                               │
                               ▼
┌─────────────────────────────────────────────────────────────┐
│                         Hermes CLI                          │
│                                                             │
│   hermes chat -q "..." -m "..." --provider custom --base-url "..." --reasoning none --resume "..." --oneshot --yolo │
│              --mcp-config <ephemeral_mcp.json>              │
│                                                             │
│   ├── Calls obsidian MCP  ──► Reads context from vault      │
│   ├── Calls companion MCP ──► Proposes tasks / asks user    │
│   └── Writes code         ──► Modifies isolated worktree    │
└──────────────────────────────┬──────────────────────────────┘
                               │
               OpenAI API (HTTP localhost:11434/v1)
                               │
                               ▼
┌─────────────────────────────────────────────────────────────┐
│                 Local Inference Engine                      │
│            (Ollama / llama.cpp / vLLM / LM Studio)          │
│                                                             │
│    Recommended: qwen2.5-coder:14b / hermes-3-llama-3.1-8b   │
└─────────────────────────────────────────────────────────────┘
```

### Key Security Invariants
- **Local-First & Cost-Free**: Zero cloud APIs or external subscription services required.
- **Strict Subprocess Security**: Executes via `subprocess.run(shell=False)` with fixed argument arrays. All identifiers are validated against flag injection (`validate_safe_identifier`).
- **Human-Controlled State**: Hermes **never** directly commits to `main`, merges branches, or writes to your Obsidian vault. It only produces proposals in Tessella's SQLite `approvals` table.
- **Isolated Worktrees**: All code edits take place inside `worktrees/wi-<id>-<slug>/`. The primary repository stays clean on `main`.

---

## 2. Prerequisites & Model Recommendations

### Hardware Guidelines
- **16 GB RAM + 8–12 GB VRAM**: Can comfortably run 7B–14B quantized models (Q4_K_M).
- **32 GB+ RAM**: Can run 14B–32B models with CPU offloading if GPU VRAM is limited.

### Recommended Models for Coding & Tool-Calling
For reliable multi-turn coding and Model Context Protocol (MCP) tool execution, choose models trained specifically for tool calling and instruction following:

| Model | Size | Strengths | Ollama Tag |
| :--- | :--- | :--- | :--- |
| **Qwen 2.5 Coder** *(Recommended)* | 14B / 7B | Top-tier coding benchmark scores, exceptional JSON/tool calling | `ollama run qwen2.5-coder:14b` |
| **Hermes 3** | 8B | Native Nous Research agent alignment, reliable tool calling | `ollama run hermes3:8b` |
| **DeepSeek Coder V2 Lite** | 16B (MoE) | Strong reasoning, lightweight active parameters | `ollama run deepseek-coder-v2:16b` |

> [!IMPORTANT]
> Models smaller than 7B (e.g. 1.5B or 3B) often struggle with structured MCP tool schemas and multi-step reasoning. We recommend at least a **7B** or **14B** quantized model.

---

## 3. Step-by-Step Installation

### Step 1: Install & Start Local Inference Engine

#### Option A: Ollama (Easiest)
1. Download and install Ollama from [ollama.com](https://ollama.com).
2. Pull the recommended model:
   ```bash
   ollama pull qwen2.5-coder:14b
   ```
3. Verify that the Ollama API server is running:
   ```bash
   # Windows PowerShell
   Invoke-RestMethod http://localhost:11434/api/tags

   # Linux / macOS
   curl http://localhost:11434/api/tags
   ```

#### Option B: LM Studio / vLLM / Local OpenAI-Compatible Server
Start your local inference server on port `11434` (or custom port) with OpenAI API compatibility enabled.

---

### Step 2: Install Hermes Agent CLI

> [!NOTE]
> The official package from Nous Research is **`hermes-agent`** (not `hermes-cli`), which registers the `hermes` executable entrypoint.

Choose one of the official installation methods:

#### Option A: Official Windows Installer (Recommended for PowerShell)
Run this command in Windows PowerShell:
```powershell
iex (irm https://hermes-agent.nousresearch.com/install.ps1)
```

#### Option B: Via `uv tool` from GitHub
```powershell
uv tool install git+https://github.com/NousResearch/hermes-agent.git
```

#### Option C: Via `pip` / `pipx`
```bash
pip install hermes-agent
# or
pipx install hermes-agent
```

Verify that the CLI executable is accessible from your terminal:
```bash
hermes --version
```

If the binary is placed in a custom directory (e.g. `%USERPROFILE%\.local\bin\hermes.exe`), note the full path for the configuration step below.

#### Verify Hermes with Ollama (Smoke Test)
Run this quick single-query smoke test in PowerShell to confirm Hermes communicates directly with your local model through Ollama without attempting to launch `llama-server`:
```powershell
hermes chat -q "hello" --oneshot -m "qwen2.5-coder:14b" --provider custom --base-url "http://localhost:11434/v1" --api-key "ollama" --reasoning none
```
If Hermes replies successfully, your local Hermes + Ollama pipeline is ready!

---

### Step 3: Interactive Wizard (`hermes setup`) Reference

During initial installation (or when running `hermes setup`), Hermes walks you through an interactive configuration prompt. Use this cheat sheet to ensure a clean, cost-free, and local-first setup compatible with Tessella:

| Prompt | Recommended Choice | Rationale for Tessella |
| :--- | :--- | :--- |
| **Import setup from Claude / Cursor?** | **`2. No`** | Tessella manages agent instructions, `.cursorrules`, and `AGENTS.md` directly. |
| **How would you like to set up Hermes?** | **`2. Full setup`** or **`3. Blank Slate`** | Gives full control to use your local Ollama/vLLM endpoint without cloud dependencies. *(Use `1. Quick Setup` only if testing with Nous's free hosted portal).* |
| **Terminal Backend** | **`1. Local`** *(or keep current `7`)* | Tessella uses native Git worktrees (`worktrees/wi-X/`) for filesystem isolation; Docker/cloud sandboxes are unnecessary. |
| **Messaging Platforms** | **Press `Enter`** *(skip all)* | Tessella manages runs and human interaction via its own local Web/Desktop Cockpit. |
| **Install Gateway Service (Auto-start on login)?** | **`2. No`** | Tessella executes Hermes on-demand via `subprocess.run(shell=False)`. A background Windows daemon is not needed. |
| **Tool Configuration (CLI)** | **Disable `8`, `11`, `23`** | Turn off **Image Generation (`8`)**, **Text-to-Speech (`11`)**, and **Computer Use (`23`)** to avoid prompts for paid external API keys. Keep **`3. Terminal`**, **`4. Files`**, **`5. Code Execution`**, and **`19. Clarifying Questions`** enabled. |
| **Browser Provider** | **`1. Local Browser`** | Uses bundled headless Chromium for zero-cost web browsing. |
| **Vision Backend** | **`1. Auto`** or **`4. Skip`** | Auto-detects based on your active LLM without requiring auxiliary keys. |
| **Web Search Provider** | **`4. DuckDuckGo (ddgs)`** *(or `17. Skip`)* | Completely free, keyless search powered by the Python `ddgs` package. |
| **Help improve Hermes (Telemetry)?** | **`2. No thanks`** | Adheres to Tessella's zero-telemetry local-first principle. |

---

### Step 4: Configure Tessella Environment

Open or create `F:\Code\Tessalight\.env` and set the following parameters:

```dotenv
# ==============================================================================
# Tessella Agent Configuration
# ==============================================================================

# Preferred default agent for newly created projects (antigravity | hermes | noop)
TESSELLA_DEFAULT_AGENT=hermes

# Path or command name for the Hermes CLI executable
TESSELLA_HERMES_BIN=hermes

# OpenAI-compatible local API endpoint
TESSELLA_LLM_BASE_URL=http://localhost:11434/v1

# API Key (Ollama does not require a real key, use 'ollama')
TESSELLA_LLM_API_KEY=ollama

# Model name matching your local engine's model tag
TESSELLA_LLM_MODEL=qwen2.5-coder:14b

# Execution timeout in seconds per agent turn (default: 600s)
TESSELLA_RUN_TIMEOUT_SECONDS=600

# ==============================================================================
# Tessella Core Paths
# ==============================================================================
CODE_ROOT=F:\Code
VAULT_ROOT=S:\Coding
TESSELLA_DATA_DIR=F:\Code\Tessalight\.tessella
TESSELLA_HOST=127.0.0.1
TESSELLA_PORT=8780
```

---

## 4. How the Hermes Adapter Operates

### Ephemeral MCP Configuration
When a run begins, Tessella writes a short-lived temporary JSON file passed to Hermes via `--mcp-config`:

```json
{
  "mcpServers": {
    "obsidian": {
      "command": "python",
      "args": ["-m", "app.mcp.obsidian_server", "--vault-root", "S:\\Coding"]
    },
    "companion": {
      "command": "python",
      "args": [
        "-m", "app.mcp.companion_server",
        "--project-id", "1",
        "--work-item-id", "4",
        "--run-id", "12",
        "--db-path", "F:\\Code\\Tessalight\\.tessella\\tessella.db",
        "--vault-root", "S:\\Coding"
      ]
    }
  }
}
```

### Available MCP Tools for Hermes
1. **`obsidian` MCP Server**:
   - `list_notes`: List Markdown files in the project's vault folder.
   - `read_note`: Read specific Markdown note content (path-jailed inside `VAULT_ROOT`).
   - `search_notes`: Search notes by keyword.
   - `read_project_context`: Return compiled summary from `Overview.md`, `Decisions.md`, and `Findings.md`.
2. **`companion` MCP Server**:
   - `ask_user(question)`: Pause execution and prompt the human for clarification.
   - `propose_task(title, description)`: Propose a checklist task under the active work item.
   - `propose_plan(title, description, steps)`: Propose a structured multi-step plan.
   - `propose_obsidian_note(rel_path, content, title)`: Propose creating or updating an Obsidian note.

### The Turn & Clarification Loop
1. **Normal Completion**: Hermes executes edits in the worktree. Tessella parses tokens and assistant messages, updates SQLite run state to `COMPLETED`, and refreshes the PR Review diff in the UI.
2. **Clarification Needed (`ask_user`)**:
   - If Hermes calls `ask_user("Should we support Windows 10?")` or outputs a question:
   - Run status changes to `PAUSED_ON_USER`.
   - Work Item status changes to `BLOCKED_ON_USER`.
   - The UI displays an answer form.
   - When the user submits an answer, Tessella resumes Hermes with `--session <native_session_id>`, providing seamless multi-turn context.

---

## 5. End-to-End Test Walkthrough

Follow these steps to verify your Hermes CLI setup:

### 1. Launch Tessella
```powershell
uv run tessella app
```
*(Or `uv run tessella serve` and open `http://127.0.0.1:8780` in your browser).*

### 2. Set Project Preferred Adapter to Hermes
- In the left sidebar, click your project card.
- In the project settings / adapter pill, ensure the adapter is set to `hermes`.
*(You can also set it via CLI: `uv run tessella project update <alias> --adapter hermes`)*.

### 3. Create a Test Work Item
1. Click **`+ New Work Item`**.
2. Title: `Add CLI version banner helper`.
3. Type: `Feature`.
4. Click **`Create Work Item`**.

### 4. Execute a Plan or Continue Coding
1. Click **`⚡ Plan`** on the work item card.
2. Watch the **Live Traces** panel:
   - Hermes starts with `--mode plan` and `--mcp-config`.
   - Hermes reads project context via `obsidian` MCP.
   - Hermes calls `propose_plan` via `companion` MCP.
3. The proposed plan appears in the **Approval Queue** on the right.
4. Click **`✓ Approve`** to accept the plan steps into your work item checklist.
5. Click **`⚡ 1-Click Implement Plan`** or **`▶ Continue Coding`** to let Hermes generate the code in the isolated Git worktree!

---

## 6. Troubleshooting & FAQs

### Q1: `Hermes execution failed: FileNotFoundError / hermes not found`
- **Cause**: The `hermes` binary is not in your system `PATH`.
- **Solution**: Set the absolute path in `F:\Code\Tessalight\.env`:
  ```dotenv
  TESSELLA_HERMES_BIN=C:\Users\<YourUser>\AppData\Local\Programs\Python\Python312\Scripts\hermes.exe
  ```

### Q2: Agent times out or hangs during generation
- **Cause**: The local LLM engine is running out of VRAM or CPU threads, causing generation to take longer than `TESSELLA_RUN_TIMEOUT_SECONDS` (default 600s).
- **Solution**:
  - Use a smaller or more aggressively quantized model (e.g. `qwen2.5-coder:7b-instruct-q4_K_M`).
  - Increase timeout in `.env`: `TESSELLA_RUN_TIMEOUT_SECONDS=1200`.

### Q3: Hermes outputs raw JSON or misses tool calls
- **Cause**: The underlying model does not properly support the Hermes tool-calling chat template.
- **Solution**: Switch to `qwen2.5-coder:14b` or `hermes3:8b`, which have dedicated native tool-calling template support in Ollama / vLLM.

### Q4: How do I switch back to Antigravity CLI?
- In Web UI: Click the adapter pill on the project card to switch between `antigravity`, `hermes`, and `noop`.
- In `.env`: Set `TESSELLA_DEFAULT_AGENT=antigravity`.

### Q5: `llama-server: command not found` / Hermes attempts to launch local llama.cpp
- **Cause**: When using local inference endpoints (like Ollama) with `--base-url`, Hermes defaults to `provider: auto`. If `--provider custom` is not explicitly passed, Hermes assumes it must spawn a local GGUF via `llama-server`.
- **Solution**: Always include `--provider custom` alongside `--base-url http://localhost:11434/v1`. Tessella's `HermesAgentAdapter` automatically includes this flag. For manual CLI runs, test with:
  ```powershell
  hermes chat -q "hello" --oneshot -m "qwen2.5-coder:14b" --provider custom --base-url "http://localhost:11434/v1" --api-key "ollama" --reasoning none
  ```
