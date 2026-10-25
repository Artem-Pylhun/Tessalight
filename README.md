# Tessella Project Companion

Tessella is a local-first, cost-free personal project companion. It helps restore project context, manage work items across isolated Git worktrees, run coding-agent sessions safely behind human approval gates, and preserve durable project knowledge in Obsidian.

## Quick Start

```powershell
# 1. Install environment
uv sync

# 2. Configure portable roots
$env:CODE_ROOT = "F:\Code"
$env:VAULT_ROOT = "F:\Obsidian\MyVault"

# 3. Initialize SQLite database & run diagnostics
uv run tessella init
uv run tessella doctor

# 4. Launch local dashboard (bound strictly to 127.0.0.1:8780)
uv run tessella serve
```

## Verification

```powershell
uv run python scripts/check_quality.py
uv run pytest
```

## Documentation

- **[The Tessella Guidebook](docs/GUIDEBOOK.md)** — Plain-English overview of the architecture, core concepts, daily workflow, and setup/CLI reference.
- **[Project Brief](docs/PROJECT_BRIEF.md)** — Scope, non-goals, and MVP boundaries.
- **[Architecture](docs/ARCHITECTURE.md)** — Component layout, adapter interface, and execution modes.
- **[Roadmap](docs/ROADMAP.md)** — Milestone progression (M1–M5).
- **[Architectural Decisions](docs/DECISIONS.md)** — Design and security decision records.
- **[Agent & Safety Rules](AGENTS.md)** — Non-negotiable engineering and security invariants.
