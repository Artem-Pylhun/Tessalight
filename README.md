# Tessella Project Companion

> **Local-first, cost-free personal project companion for software engineers and coding agents.**

Tessella helps developers restore context across repositories, manage granular work items across isolated Git worktrees, orchestrate coding agents (**Google Antigravity CLI**, **Hermes CLI**, or offline **Noop**) behind strict human approval gates, and synchronize durable architectural knowledge with Obsidian.

---

## ⚡ Core Capabilities

- **🛡️ Isolated Git Worktrees**: Every coding work item runs in its own dedicated Git worktree (`worktrees/wi-<id>-<slug>/`). The primary repository checkout stays clean on `main`.
- **⚖️ Human-in-the-Loop Approval Queue**: Agents propose; deterministic Python code executes. Plans, tasks, and Obsidian notes require explicit human approval (`✓ Approve`) before touching disk or vault.
- **🧠 Durable Obsidian Knowledge Base**: Path-jailed vault synchronization. Generates and synchronizes the architectural triad (`Overview.md`, `Decisions.md`, `Findings.md`) with in-repo `.cursorrules`, `AGENTS.md`, and `docs/DECISIONS.md`.
- **🤖 Multi-Agent Adapter Runtime**: Pluggable adapter architecture behind [`CodingAgentAdapter`](app/agents/base.py):
  - **Google Antigravity CLI (`agy`)**: Native Google DeepMind agent with ephemeral sandbox plugins.
  - **Hermes CLI**: Completely offline, open-weights agent by Nous Research powered by Ollama, vLLM, or llama.cpp.
  - **Noop**: Safe dry-run and headless test harness adapter.
- **📊 Client Release Reports**: Generate stakeholder-ready release acceptance reports with test evidence, shipped features, and commit logs (exportable as printable HTML / PDF).
- **🧪 Live Test Streaming & Pre-Flight Checks**: Stream test runs (`pytest`, `npm test`, `cargo test`) in real-time before confirming branch merges into `main`.
- **🎙️ Voice & Audio Commands**: Built-in speech dictation and hands-free cockpit commands.
- **⌨️ Command Palette (`Ctrl+K`)**: Rapid keyboard navigation across projects, tasks, diffs, and adapter settings.
- **🖥️ Standalone Desktop Window**: Launches as a clean native desktop window (via Edge/Chrome `--app=` mode) with zero Electron bloat.

---

## 📋 Prerequisites

- **Python**: 3.12 or newer
- **uv**: Modern, ultra-fast Python package and project manager ([astral.sh/uv](https://astral.sh/uv))
- **Git**: 2.30+ installed and available in system `PATH`
- **Optional Tools**:
  - **Obsidian**: For durable human-curated project knowledge bases ([obsidian.md](https://obsidian.md))
  - **Ollama / Local LLM**: For offline Hermes CLI agent operation ([ollama.com](https://ollama.com))
  - **Google Antigravity CLI**: For cloud/IDE agent workflows (`agy`)

---

## 🚀 Quick Start

### 1. Clone & Install Dependencies

```powershell
# Clone the repository
git clone https://github.com/Artem-Pylhun/Tessalight.git
cd Tessalight

# Install virtualenv and all dependencies with uv
uv sync
```

### 2. Configure Environment

Copy the provided environment template:

```powershell
# Windows
copy .env.example .env

# Linux / macOS
cp .env.example .env
```

Open `.env` and set your base paths:
```dotenv
CODE_ROOT=F:\Code
VAULT_ROOT=S:\Coding
TESSELLA_DATA_DIR=F:\Code\Tessalight\.tessella
```

### 3. Initialize Database & Run Diagnostics

```powershell
# Initialize SQLite database with WAL mode
uv run tessella init

# Run system doctor to verify Git, SQLite, roots, and agent binaries
uv run tessella doctor
```

### 4. Register a Project

```powershell
uv run tessella project add "Tessella" `
  --repo '$CODE_ROOT/Tessalight' `
  --obsidian "Projects/Tessalight" `
  --alias tessella `
  --adapter antigravity `
  --focus
```

### 5. Launch Tessella

```powershell
# Option A: Standalone Windows Desktop App Window (Edge/Chrome app mode)
uv run tessella app

# Option B: Standard Local Web Server (binds to 127.0.0.1:8780)
uv run tessella serve
```

*(You can also double-click `Tessella.bat` in the project root to start the app instantly on Windows).*

---

## 🤖 Supported Coding Agent Adapters

Tessella provides built-in adapters configured via the project settings or `.env`:

### 1. Google Antigravity CLI (`agy`)
- **Default for cloud/IDE workflows**: Leverages Google Antigravity agent CLI.
- **Modes**: Automatically switches between `--mode plan` (for read-only research) and `--mode accept-edits` (for coding worktree writes).
- **Ephemeral MCP plugin**: Stages temporary `.agents/plugins/tessella-runtime` outside target repositories to keep Git status pristine.

### 2. Hermes CLI (Local & Cost-Free)
- **100% Offline & Open-Weights**: Powered by Nous Research Hermes CLI connecting to local inference engines (Ollama, vLLM, llama.cpp, LM Studio).
- **Recommended Models**: `qwen2.5-coder:14b`, `hermes3:8b`, `deepseek-coder-v2:16b`.
- **Ephemeral MCP Sidecars**: Automatically injects path-jailed `obsidian` and `companion` JSON-RPC servers.
- **Clarification Loop**: Seamlessly pauses on agent questions (`ask_user`), prompts the user in the Web UI, and resumes with `--session <id>`.

👉 **[Read the Full Hermes CLI Setup & Integration Guide](docs/HERMES_SETUP_GUIDE.md)** for detailed installation, GPU/RAM recommendations, and step-by-step walkthroughs.

### 3. Noop Adapter
- **Offline & Mock Testing**: Executes deterministic simulation turns without calling external LLMs or APIs.
- Useful for test suites, air-gapped demo runs, and pipeline verifications.

---

## 🛠️ CLI Reference

Tessella includes a full CLI utility suite:

```bash
# General
tessella init                          # Initialize SQLite WAL database and schema
tessella doctor                        # Verify dependencies, paths, and agent binaries
tessella serve [--host 127.0.0.1]      # Start local HTTP server on port 8780
tessella app                           # Launch standalone native desktop app window

# Project Management
tessella project list                  # List all registered repositories
tessella project add <name> --repo <path> [--obsidian <folder>] [--adapter <name>] [--focus]
tessella project focus <alias|id>      # Switch current dashboard focus
tessella project update <alias|id> [--adapter <name>] [--repo <path>]
tessella project scan <alias|id>       # Scan codebase topology & propose Obsidian docs

# Client Reports
tessella report <project_id>           # Generate printable client release report
```

---

## ⚙️ Environment Configuration Reference

All settings can be configured via environment variables or `.env`:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `CODE_ROOT` | *(none)* | Base directory for source code repositories (e.g. `F:\Code`). |
| `VAULT_ROOT` | *(none)* | Root folder of human-curated Obsidian Markdown vault (e.g. `S:\Coding`). |
| `TESSELLA_DATA_DIR` | `~/.tessella` | Root runtime folder for databases and Git worktrees. |
| `TESSELLA_DB_PATH` | `$DATA_DIR/tessella.db` | SQLite database file location. |
| `TESSELLA_WORKTREES_DIR`| `$DATA_DIR/worktrees` | Directory where isolated Git worktree clones are stored. |
| `TESSELLA_HOST` | `127.0.0.1` | Local loopback bind address (enforced by security middleware). |
| `TESSELLA_PORT` | `8780` | Local web port. |
| `TESSELLA_DEFAULT_AGENT` | `antigravity` | Default adapter for new projects (`antigravity`, `hermes`, `noop`). |
| `TESSELLA_AGY_BIN` | `agy` | Command name or binary path for Google Antigravity CLI. |
| `TESSELLA_AGY_EFFORT` | `""` | Reasoning effort for Antigravity (`low`, `medium`, `high`, `xhigh`, `max`). |
| `TESSELLA_HERMES_BIN` | `hermes` | Command name or binary path for Hermes CLI. |
| `TESSELLA_LLM_BASE_URL` | `http://localhost:11434/v1` | OpenAI-compatible endpoint for local inference (Ollama/vLLM). |
| `TESSELLA_LLM_API_KEY` | `ollama` | API key for local inference engine. |
| `TESSELLA_LLM_MODEL` | `default` | Model identifier tag for local LLM (e.g. `qwen2.5-coder:14b`). |
| `TESSELLA_MAX_CONCURRENT_RUNS` | `2` | Maximum concurrent background agent executions. |
| `TESSELLA_RUN_TIMEOUT_SECONDS` | `600` | Safety timeout before aborting a stalled agent subprocess. |
| `TESSELLA_APPLY_TEXT_TOOL_CALLS` | `1` | Apply write/edit tool calls that local (Hermes) models print as text inside the worktree; `0` disables. |

---

## 🧪 Verification & Testing

Every meaningful behavior in Tessella has automated test coverage:

```powershell
# Run code quality & safety checks
uv run python scripts/check_quality.py

# Run full pytest test suite
uv run pytest

# Validate Antigravity companion plugin (if agy is installed)
agy plugin validate .agents/plugins/tessella --strict
```

---

## 📚 Documentation Index

- **[Hermes CLI Setup Guide](docs/HERMES_SETUP_GUIDE.md)** — Step-by-step installation, Ollama/vLLM models, and tool-calling integration.
- **[The Tessella Guidebook](docs/GUIDEBOOK.md)** — Comprehensive architecture, mental model, and daily workflow guide.
- **[Architectural Decisions (ADRs)](docs/DECISIONS.md)** — Design decisions, safety invariants, and constraints.
- **[Project Brief & MVP Scope](docs/PROJECT_BRIEF.md)** — Product boundaries and principles.
- **[Architecture Specification](docs/ARCHITECTURE.md)** — Subsystem layout, data models, and services.
- **[Milestone Roadmap](docs/ROADMAP.md)** — Progress from initial prototype through advanced cockpit releases.
- **[Coding Agent & Safety Invariants](AGENTS.md)** — Non-negotiable engineering and security invariants.

---

## 📄 License

Tessella is a local-first personal companion developed under the MIT License.
Zero telemetry. Zero external cloud dependencies. Your code and knowledge remain 100% on your machine.
