"""Cross-project Obsidian knowledge reuse service using SQLite FTS5 to seed new projects from prior decisions & episodes."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from app.config import Settings
from app.models import Approval, ProposalType
from app.security import redact_secrets
from app.services.approvals import ApprovalService
from app.services.projects import ProjectService

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}")


class KnowledgeReuseService:
    """Search durable notes across all projects and propose starter knowledge notes for new projects."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings
        self._projects = ProjectService(conn, settings)
        self._approvals = ApprovalService(conn, vault_root=settings.vault_root)

    def search_cross_project_knowledge(
        self,
        query: str = "",
        *,
        exclude_project_id: int | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Query notes_fts across projects (or fallback to recent decision/finding notes) with project attribution."""
        tokens = _TOKEN_RE.findall(query or "")
        rows: list[sqlite3.Row] = []

        if tokens:
            match_expr = " OR ".join(f'"{t}"' for t in tokens[:12])
            try:
                if exclude_project_id is not None:
                    rows = self._conn.execute(
                        """
                        SELECT n.*, p.name AS project_name, p.slug AS project_slug
                        FROM notes_fts f
                        JOIN notes n ON n.id = f.rowid
                        JOIN projects p ON p.id = n.project_id
                        WHERE f.notes_fts MATCH ? AND n.project_id != ?
                        ORDER BY bm25(f.notes_fts) ASC, n.id DESC
                        LIMIT ?
                        """,
                        (match_expr, exclude_project_id, max(1, int(limit))),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        """
                        SELECT n.*, p.name AS project_name, p.slug AS project_slug
                        FROM notes_fts f
                        JOIN notes n ON n.id = f.rowid
                        JOIN projects p ON p.id = n.project_id
                        WHERE f.notes_fts MATCH ?
                        ORDER BY bm25(f.notes_fts) ASC, n.id DESC
                        LIMIT ?
                        """,
                        (match_expr, max(1, int(limit))),
                    ).fetchall()
            except Exception:
                rows = []

        if not rows:
            if exclude_project_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT n.*, p.name AS project_name, p.slug AS project_slug
                    FROM notes n
                    JOIN projects p ON p.id = n.project_id
                    WHERE n.project_id != ?
                      AND n.note_type IN ('decision', 'finding', 'overview')
                    ORDER BY n.id DESC
                    LIMIT ?
                    """,
                    (exclude_project_id, max(1, int(limit))),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT n.*, p.name AS project_name, p.slug AS project_slug
                    FROM notes n
                    JOIN projects p ON p.id = n.project_id
                    WHERE n.note_type IN ('decision', 'finding', 'overview')
                    ORDER BY n.id DESC
                    LIMIT ?
                    """,
                    (max(1, int(limit)),),
                ).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            safe_content, _ = redact_secrets(str(r["content"] or ""))
            results.append(
                {
                    "note_id": int(r["id"]),
                    "source_project_id": int(r["project_id"]),
                    "source_project_name": str(r["project_name"]),
                    "source_project_slug": str(r["project_slug"]),
                    "title": str(r["title"]),
                    "note_type": str(r["note_type"]),
                    "obsidian_rel_path": str(r["obsidian_rel_path"] or ""),
                    "content": safe_content,
                }
            )
        return results

    def propose_project_starter_knowledge(
        self,
        target_project_id: int,
        *,
        query: str = "",
        limit: int = 6,
    ) -> Approval:
        """Synthesize cross-project architectural decisions and episodes into a human-gated starter note proposal."""
        target_proj = self._projects.get_project(target_project_id)
        search_q = query.strip() or target_proj.name
        hits = self.search_cross_project_knowledge(
            search_q,
            exclude_project_id=target_proj.id,
            limit=limit,
        )

        obs_prefix = (target_proj.obsidian_path or f"Projects/{target_proj.slug}").strip().strip("/")
        rel_path = f"{obs_prefix}/Inherited-Patterns.md"

        lines = [
            f"# Inherited Architecture & Episodic Patterns — {target_proj.name}",
            "",
            "This starter note consolidates proven architectural decisions and episodic findings "
            "from prior Tessella projects in your Obsidian vault.",
            "",
        ]

        if not hits:
            lines.append("_No prior cross-project decisions or episodes were found in the vault yet._")
        else:
            for item in hits:
                excerpt = item["content"][:600].strip()
                lines.extend(
                    [
                        f"## [{item['source_project_name']}] {item['title']} (`{item['note_type']}`)",
                        f"- **Source Path**: `{item['obsidian_rel_path'] or 'sqlite-note'}`",
                        "",
                        excerpt,
                        "",
                    ]
                )

        return self._approvals.propose(
            project_id=target_proj.id,
            work_item_id=None,
            run_id=None,
            proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
            payload={
                "rel_path": rel_path,
                "title": f"Inherited Patterns — {target_proj.name}",
                "note_type": "decision",
                "content": "\n".join(lines),
            },
        )
