# Tessella Project Companion

Tessella is a local-first, cost-free personal project companion. It helps restore project context, manage work items across isolated Git worktrees, run coding-agent sessions (**Antigravity CLI (`agy`)**, **Hermes CLI**, or offline **Noop**) safely behind human approval gates, and preserve durable project knowledge in Obsidian.

## Quick Start (Standalone Windows App)

```powershell
# 1. Install environment
uv sync

# 2. Configure portable roots
$env:CODE_ROOT = "F:\Code"
$env:VAULT_ROOT = "S:\Coding"

# 3. Initialize SQLite database & verify CLI / roots
uv run tessella init
uv run tessella doctor

# 4. Register project using Antigravity CLI ('agy')
uv run tessella project add "Tessella" `
  --repo '$CODE_ROOT/Tessalight' `
  --obsidian "Projects/Tessalight" `
  --alias tessella `
  --adapter antigravity `
  --focus

# 5. Launch as a standalone Windows Desktop App window (or double-click Tessella.bat)
uv run tessella app
```

*(Prefer a standard browser tab instead? Run `uv run tessella serve` and open `http://127.0.0.1:8780`.)*

## Verification

```powershell
uv run python scripts/check_quality.py
uv run pytest
agy plugin validate .agents/plugins/tessella --strict
```

## Documentation

- **[The Tessella Guidebook](docs/GUIDEBOOK.md)** — Plain-English overview of the architecture, core concepts, daily workflow, and setup/CLI reference.
- **[Project Brief](docs/PROJECT_BRIEF.md)** — Scope, non-goals, and MVP boundaries.
- **[Architecture](docs/ARCHITECTURE.md)** — Component layout, adapter interface, and execution modes.
- **[Roadmap](docs/ROADMAP.md)** — Milestone progression (M1–M5+).
- **[Architectural Decisions](docs/DECISIONS.md)** — Design and security decision records.
- **[Agent & Safety Rules](AGENTS.md)** — Non-negotiable engineering and security invariants.
