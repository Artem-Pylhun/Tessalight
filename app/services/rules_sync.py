"""Bidirectional Obsidian -> In-Repo Rules Auto-Sync service with atomic writes and diff preview."""

from __future__ import annotations

import difflib
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from app.config import Settings, expand_configured_path
from app.models import NoteType, utc_now_iso
from app.services import NotFoundError, SecurityViolationError, ValidationError
from app.services.projects import ProjectService


class RulesSyncService:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings
        self._projects = ProjectService(conn, settings)

    def _resolve_repo_root(self, project: Any) -> Path:
        return expand_configured_path(
            project.repo_path,
            code_root=self._settings.code_root,
            vault_root=self._settings.vault_root,
        ).resolve()

    def _locate_obsidian_decisions(self, project: Any) -> tuple[str, str]:
        """Locate Decisions.md inside path-jailed vault root and return (rel_path, content)."""
        vault_root = self._settings.vault_root.resolve()
        candidates: list[Path] = []

        if project.obsidian_path:
            clean_rel = project.obsidian_path.strip().strip("/\\").replace("\\", "/")
            candidates.append(vault_root / clean_rel / "Decisions.md")
            candidates.append(vault_root / clean_rel)

        candidates.append(vault_root / "Projects" / project.name / "Decisions.md")
        candidates.append(vault_root / "Projects" / project.slug / "Decisions.md")

        for c in candidates:
            resolved = c.resolve()
            if not resolved.is_relative_to(vault_root):
                continue
            if resolved.exists() and resolved.is_file():
                content = resolved.read_text(encoding="utf-8")
                return resolved.relative_to(vault_root).as_posix(), content

        # Check SQLite notes table for decision notes if no file found on disk
        rows = self._conn.execute(
            "SELECT obsidian_rel_path, content FROM notes WHERE project_id = ? AND note_type = 'decision' ORDER BY id DESC",
            (project.id,),
        ).fetchall()
        for r in rows:
            if r["content"]:
                return str(r["obsidian_rel_path"] or "Decisions.md"), str(r["content"])

        return "Decisions.md", ""

    def _build_decisions_markdown(self, project: Any, obsidian_content: str) -> str:
        timestamp = utc_now_iso()[:19].replace("T", " ")
        header = f"# Architectural Decisions Log — {project.name}\n\n"
        meta = f"> Synchronized automatically from Obsidian on {timestamp} (UTC).\n\n"

        body = obsidian_content.strip()
        if not body:
            body = (
                "## 1. Initial Architecture Baseline\n\n"
                "- **Status:** Approved\n"
                "- **Context:** Project registered in Tessella companion.\n"
                "- **Decision:** Use local-first architecture, strict subprocess security, and isolated Git worktrees.\n"
            )

        return header + meta + "---\n\n" + body + "\n"

    def _build_cursorrules(self, project: Any, obsidian_content: str) -> str:
        timestamp = utc_now_iso()[:19].replace("T", " ")
        rules = [
            f"# {project.name} — Coding Rules for IDE Agents (.cursorrules)",
            f"# Synced from Obsidian on {timestamp}",
            "",
            "## Architecture Principles",
            "- Local-first & Cost-free: Never introduce paid cloud APIs or external docker services.",
            "- Safe Subprocess: Always use shell=False with fixed argument arrays.",
            "- Git Integrity: Never run automated merge, rebase, or push without human review.",
            "- Test Verification: Ensure automated test suite passes before proposing changes.",
            "",
            "## Approved Decisions & Constraints",
        ]

        if obsidian_content:
            # Extract bullet points or decision headers
            for line in obsidian_content.splitlines():
                line_s = line.strip()
                if line_s.startswith("## ") or line_s.startswith("### "):
                    rules.append(f"- {line_s.lstrip('#').strip()}")
                elif line_s.startswith("- **Decision:**") or line_s.startswith("- **Decision**:"):
                    rules.append(f"  {line_s}")
        else:
            rules.append("- Standard local-first patterns apply.")

        return "\n".join(rules) + "\n"

    def _build_agents_md(self, current_content: str, cursorrules_text: str) -> str:
        snippet = (
            "<!-- START_TESSELLA_RULES -->\n"
            "## In-Repo Coding Rules (Synced from Obsidian)\n\n"
            + cursorrules_text.strip()
            + "\n<!-- END_TESSELLA_RULES -->"
        )

        if not current_content:
            return (
                f"# Agent Guidelines\n\n"
                "Guidelines and instructions for coding agents working in this repository.\n\n"
                + snippet
                + "\n"
            )

        marker_re = re.compile(
            r"<!-- START_TESSELLA_RULES -->.*?<!-- END_TESSELLA_RULES -->",
            re.DOTALL,
        )
        if marker_re.search(current_content):
            return marker_re.sub(snippet, current_content)
        return current_content.rstrip() + "\n\n" + snippet + "\n"

    def preview_sync(self, project_id: int) -> dict[str, Any]:
        """Compute unified diffs for in-repo rules without mutating the filesystem."""
        project = self._projects.get_project(project_id)
        repo_root = self._resolve_repo_root(project)

        obs_rel, obs_content = self._locate_obsidian_decisions(project)
        decisions_md_target = self._build_decisions_markdown(project, obs_content)
        cursorrules_target = self._build_cursorrules(project, obs_content)

        agents_file = repo_root / "AGENTS.md"
        current_agents = (
            agents_file.read_text(encoding="utf-8")
            if agents_file.exists() and agents_file.is_file()
            else ""
        )
        agents_md_target = self._build_agents_md(current_agents, cursorrules_target)

        targets = [
            ("docs/DECISIONS.md", decisions_md_target),
            (".cursorrules", cursorrules_target),
            ("AGENTS.md", agents_md_target),
        ]

        files: list[dict[str, Any]] = []
        has_any_change = False

        for rel_path, target_content in targets:
            full_path = (repo_root / rel_path).resolve()
            current_text = ""
            if full_path.exists() and full_path.is_file():
                current_text = full_path.read_text(encoding="utf-8")

            diff_lines = list(
                difflib.unified_diff(
                    current_text.splitlines(keepends=True),
                    target_content.splitlines(keepends=True),
                    fromfile=f"a/{rel_path}",
                    tofile=f"b/{rel_path}",
                )
            )
            diff_text = "".join(diff_lines)
            has_diff = len(diff_lines) > 0
            if has_diff:
                has_any_change = True

            files.append({
                "rel_path": rel_path,
                "has_changes": has_diff,
                "diff": diff_text,
                "target_content": target_content,
                "exists_on_disk": full_path.exists(),
            })

        return {
            "project_id": project_id,
            "project_name": project.name,
            "obsidian_source": obs_rel,
            "has_changes": has_any_change,
            "files": files,
        }

    def apply_sync(self, project_id: int) -> dict[str, Any]:
        """Atomically sync approved decisions and rules into the in-repo files."""
        preview = self.preview_sync(project_id)
        project = self._projects.get_project(project_id)
        repo_root = self._resolve_repo_root(project)

        if not repo_root.exists() or not repo_root.is_dir():
            raise ValidationError(f"Target repository {repo_root} does not exist.")

        synced_files: list[str] = []

        for item in preview["files"]:
            rel_path = item["rel_path"]
            target_content = item["target_content"]
            target_path = (repo_root / rel_path).resolve()

            # Security path jailing: must be strictly inside repo_root
            if not target_path.is_relative_to(repo_root):
                raise SecurityViolationError(
                    f"Path escape attempt: {target_path} is outside repository root {repo_root}"
                )

            # Ensure parent directories exist
            target_path.parent.mkdir(parents=True, exist_ok=True)

            # Atomic write: temporary file in same directory, flush, fsync, atomic replace
            tmp_path = target_path.with_name(f".{target_path.name}.tmp.{os.getpid()}")
            try:
                with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(target_content)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, target_path)
                synced_files.append(rel_path)
            except Exception:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
                raise

        return {
            "project_id": project_id,
            "synced_files": synced_files,
            "count": len(synced_files),
            "executed_at": utc_now_iso(),
        }
