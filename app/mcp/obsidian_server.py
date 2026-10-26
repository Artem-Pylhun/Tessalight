"""Read-only, path-jailed obsidian-mcp server for Tessella Project Companion."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import os
from pathlib import Path
import sys
from typing import Any

from app.mcp.jsonrpc import JSONRPCServer
from app.security import redact_secrets
from app.services import SecurityViolationError, ValidationError
from app.services.obsidian import (
    BLOCKED_VAULT_DIRS,
    ObsidianBriefingReader,
    validate_relative_markdown_path,
)


def create_obsidian_server(vault_root: Path | None) -> JSONRPCServer:
    """Create a strictly read-only, path-jailed MCP server for an Obsidian vault."""
    resolved_vault = vault_root.expanduser().resolve() if vault_root is not None else None
    reader = ObsidianBriefingReader(resolved_vault) if resolved_vault is not None else None
    server = JSONRPCServer(server_name="tessella-obsidian-mcp")

    def _require_vault() -> tuple[Path, ObsidianBriefingReader]:
        if resolved_vault is None or reader is None:
            raise ValidationError(
                "VAULT_ROOT is not configured. Set VAULT_ROOT or TESSELLA_VAULT_ROOT to access Obsidian notes."
            )
        return resolved_vault, reader

    def _handle_list_notes(args: dict[str, Any]) -> list[dict[str, Any]]:
        vault_dir, active_reader = _require_vault()
        project_folder = str(args.get("project_folder", "")).strip()
        target_dir = active_reader.resolve_safe_dir(project_folder)
        if not target_dir.exists() or not target_dir.is_dir():
            return []

        results: list[dict[str, Any]] = []
        for root, dirs, files in os.walk(str(target_dir)):
            # Filter out blocked and hidden directories in-place
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(".") and d.lower() not in BLOCKED_VAULT_DIRS
            ]
            for file_name in sorted(files):
                if file_name.startswith(".") or not file_name.lower().endswith(".md"):
                    continue
                file_path = Path(root) / file_name
                try:
                    resolved = file_path.resolve()
                    if not resolved.is_relative_to(vault_dir):
                        continue
                    clean_rel = resolved.relative_to(vault_dir).as_posix()
                    # Re-verify through path jail validator
                    validate_relative_markdown_path(clean_rel)
                    title = file_path.stem
                    results.append({"rel_path": clean_rel, "title": title})
                except SecurityViolationError:
                    continue
        return results

    def _handle_read_note(args: dict[str, Any]) -> dict[str, Any]:
        _, active_reader = _require_vault()
        rel_path = str(args.get("rel_path", "")).strip()
        category = str(args.get("category", "general")).strip()
        snapshot = active_reader.read_note(rel_path, category=category)
        return asdict(snapshot)

    def _handle_search_notes(args: dict[str, Any]) -> list[dict[str, Any]]:
        _, active_reader = _require_vault()
        query = str(args.get("query", "")).strip()
        if not query:
            return []
        query_lower = query.lower()
        project_folder = str(args.get("project_folder", "")).strip()
        all_notes = _handle_list_notes({"project_folder": project_folder})

        matches: list[dict[str, Any]] = []
        for note_info in all_notes:
            rel = note_info["rel_path"]
            try:
                snap = active_reader.read_note(rel)
                if query_lower in snap.content.lower() or query_lower in snap.title.lower():
                    # Extract matching excerpt
                    lines = snap.content.splitlines()
                    matching_snippets = [
                        ln.strip() for ln in lines if query_lower in ln.lower()
                    ]
                    snippet = " ... ".join(matching_snippets[:3])
                    safe_snippet, _ = redact_secrets(snippet[:300])
                    matches.append(
                        {
                            "rel_path": snap.rel_path,
                            "title": snap.title,
                            "preview": snap.preview,
                            "match_snippet": safe_snippet,
                            "sha256": snap.sha256,
                        }
                    )
            except Exception:
                continue
        return matches

    def _handle_read_project_context(args: dict[str, Any]) -> dict[str, Any]:
        _, active_reader = _require_vault()
        proj_obsidian_path = str(args.get("project_obsidian_path", "")).strip()
        snapshot = active_reader.read_project_context(proj_obsidian_path)
        return asdict(snapshot)

    # Register read-only tools
    server.register_tool(
        name="list_notes",
        description="List Markdown notes inside the Obsidian vault, optionally scoped to a project folder.",
        input_schema={
            "type": "object",
            "properties": {
                "project_folder": {
                    "type": "string",
                    "description": "Optional vault-relative folder to list notes from (e.g. 'Projects/Alpha').",
                }
            },
        },
        handler=_handle_list_notes,
    )

    server.register_tool(
        name="read_note",
        description="Read a single Markdown note from the Obsidian vault by vault-relative path.",
        input_schema={
            "type": "object",
            "properties": {
                "rel_path": {
                    "type": "string",
                    "description": "Vault-relative Markdown path (e.g. 'Projects/Alpha/Overview.md').",
                },
                "category": {
                    "type": "string",
                    "description": "Optional note category label.",
                },
            },
            "required": ["rel_path"],
        },
        handler=_handle_read_note,
    )

    server.register_tool(
        name="search_notes",
        description="Search Markdown notes inside the Obsidian vault for text matching query.",
        input_schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search keyword or phrase.",
                },
                "project_folder": {
                    "type": "string",
                    "description": "Optional vault-relative folder to limit search to.",
                },
            },
            "required": ["query"],
        },
        handler=_handle_search_notes,
    )

    server.register_tool(
        name="read_project_context",
        description="Read structured project context (Overview, Decisions, Findings, latest Handoffs).",
        input_schema={
            "type": "object",
            "properties": {
                "project_obsidian_path": {
                    "type": "string",
                    "description": "Project relative folder inside the Obsidian vault.",
                }
            },
            "required": ["project_obsidian_path"],
        },
        handler=_handle_read_project_context,
    )

    return server


def main() -> int:
    parser = argparse.ArgumentParser(description="Tessella read-only obsidian-mcp server")
    parser.add_argument("--vault-root", default=None, help="Root path of Obsidian vault")
    args = parser.parse_args()

    raw_vault = args.vault_root or os.environ.get("TESSELLA_VAULT_ROOT") or os.environ.get("VAULT_ROOT")
    vault_path = Path(raw_vault).expanduser().resolve() if raw_vault else None
    server = create_obsidian_server(vault_path)
    server.run_stdio()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
