---
name: tessella-companion
description: Workflow and tool guide for self-improving Tessella or working on Tessella-managed projects using tessella-obsidian and tessella-companion MCP servers.
---

# Tessella Companion Workflow for Antigravity

Activate this skill when working inside Tessella or any repository orchestrated by Tessella Project Companion.

## 1. Context Restoration (Read-Only Obsidian Vault)
Use the `tessella-obsidian` MCP tools to inspect durable human-curated project notes before planning or writing code:
- `read_project_context`: Load `Overview.md`, `Decisions.md`, `Findings.md`, and recent `Handoffs/` for the project folder (e.g. `Projects/Tessalight`).
- `list_notes` / `search_notes` / `read_note`: Search or inspect specific Markdown notes inside `$VAULT_ROOT`.

## 2. Human-Approved Proposals (`tessella-companion`)
Never directly mutate Obsidian vault files or mark work items `DONE`. Instead, emit structured proposals via `tessella-companion`:
- `propose_plan`: Propose a multi-step implementation plan (`title`, `steps`, `description`) so the user can approve it into tracked SQLite tasks.
- `propose_task`: Propose an individual follow-up task (`title`, `description`).
- `propose_work_item`: Propose a new feature, bug, refactor, research, or docs work item.
- `propose_obsidian_note`: Propose creating or updating an Obsidian note (`rel_path`, `content`, `mode`, `expected_sha256`).
- `ask_user`: Record a blocking clarification question (`question`) when requirements are ambiguous.

## 3. Self-Improvement Verification Checklist
Whenever modifying Tessella itself:
1. Run static safety checks: `uv run --no-sync python scripts/check_quality.py` (ensures zero forbidden imports, `shell=False` on all subprocess calls, and zero external CDNs in HTML templates).
2. Run the test suite: `uv run --no-sync pytest`.
3. Never run `git merge`, `git rebase`, `git push`, or destructive branch deletions.
