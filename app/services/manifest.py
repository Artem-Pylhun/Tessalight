"""Portable project manifest export and import service for multi-PC synchronization."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from app.config import Settings
from app.db import immediate_transaction
from app.models import Project, utc_now_iso
from app.repositories.projects import ProjectRepository
from app.services import ValidationError
from app.services.projects import ProjectService


class ManifestService:
    """Exports and imports portable project manifests with $CODE_ROOT and $VAULT_ROOT abstraction."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings
        self._projects = ProjectService(conn, settings)
        self._repo = ProjectRepository(conn)

    def export_manifest(self) -> dict[str, Any]:
        """Export all registered projects as a portable JSON-serializable manifest dictionary."""
        projects = self._projects.list_projects()
        items = []
        for p in projects:
            items.append(
                {
                    "name": p.name,
                    "slug": p.slug,
                    "alias": p.alias,
                    "repo_path": p.repo_path,
                    "obsidian_path": p.obsidian_path,
                    "preferred_adapter": p.preferred_adapter,
                    "default_branch": p.default_branch,
                    "test_command": p.test_command,
                    "is_focused": p.is_focused,
                }
            )
        return {
            "version": "1.0",
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "projects": items,
        }

    def import_manifest(
        self,
        manifest_data: dict[str, Any],
        *,
        overwrite: bool = False,
    ) -> list[Project]:
        """Import projects from manifest data, validating portable paths and updating if overwrite is enabled."""
        if not isinstance(manifest_data, dict):
            raise ValidationError("Invalid manifest data: expected a dictionary.")

        projects_raw = manifest_data.get("projects")
        if not isinstance(projects_raw, list):
            raise ValidationError("Invalid manifest data: 'projects' list missing.")

        imported: list[Project] = []
        with immediate_transaction(self._conn):
            for entry in projects_raw:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name", "")).strip()
                repo_path = str(entry.get("repo_path", "")).strip()
                if not name or not repo_path:
                    continue

                alias = entry.get("alias")
                clean_alias = str(alias).strip() if alias is not None else None
                obsidian_path = str(entry.get("obsidian_path", "")).strip()
                preferred_adapter = str(entry.get("preferred_adapter", "noop")).strip() or "noop"
                default_branch = str(entry.get("default_branch", "main")).strip() or "main"
                test_command = str(entry.get("test_command", "")).strip()
                is_focused = bool(entry.get("is_focused", False))

                existing = self._repo.get_by_identifier(name)
                if existing is not None:
                    if overwrite:
                        now = utc_now_iso()
                        self._conn.execute(
                            """
                            UPDATE projects
                            SET alias = ?, repo_path = ?, obsidian_path = ?,
                                preferred_adapter = ?, default_branch = ?, test_command = ?,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                clean_alias,
                                repo_path,
                                obsidian_path,
                                preferred_adapter,
                                default_branch,
                                test_command,
                                now,
                                existing.id,
                            ),
                        )
                        updated = self._repo.get_by_id(existing.id)
                        assert updated is not None
                        imported.append(updated)
                    else:
                        imported.append(existing)
                else:
                    proj = self._projects.register_project(
                        name=name,
                        repo_path=repo_path,
                        alias=clean_alias,
                        obsidian_path=obsidian_path,
                        preferred_adapter=preferred_adapter,
                        default_branch=default_branch,
                        test_command=test_command,
                        focus=is_focused,
                    )
                    imported.append(proj)

        return imported
