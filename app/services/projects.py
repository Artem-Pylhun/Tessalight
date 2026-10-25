"""Project registry and current-focus management service."""

from __future__ import annotations

from pathlib import Path
import re
import sqlite3

from app.config import ConfigError, Settings
from app.models import Project, slugify
from app.repositories.projects import ProjectRepository
from app.services import ConflictError, NotFoundError, SecurityViolationError, ValidationError

_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_SAFE_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


class ProjectService:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings
        self._repo = ProjectRepository(conn)

    def register_project(
        self,
        *,
        name: str,
        repo_path: str,
        alias: str | None = None,
        obsidian_path: str = "",
        preferred_adapter: str = "noop",
        default_branch: str = "main",
        test_command: str = "",
        focus: bool = False,
    ) -> Project:
        clean_name = name.strip()
        if not clean_name:
            raise ValidationError("Project name cannot be empty.")

        clean_branch = default_branch.strip() or "main"
        if not _SAFE_BRANCH_RE.match(clean_branch) or ".." in clean_branch:
            raise ValidationError(f"Invalid default branch name: {clean_branch!r}")

        clean_alias: str | None = None
        if alias is not None and alias.strip():
            clean_alias = alias.strip()
            if not _SAFE_ALIAS_RE.match(clean_alias):
                raise ValidationError(f"Invalid project alias: {clean_alias!r}")

        clean_repo_path = repo_path.strip()
        if not clean_repo_path:
            raise ValidationError("Repository path cannot be empty.")

        try:
            self._settings.resolve_repo_path(clean_repo_path)
        except ConfigError as exc:
            raise ValidationError(str(exc)) from exc

        clean_obs_path = obsidian_path.strip()
        if clean_obs_path:
            try:
                resolved_obs = self._settings.resolve_obsidian_folder(clean_obs_path)
            except ConfigError as exc:
                raise ValidationError(str(exc)) from exc
            if (
                resolved_obs is not None
                and self._settings.vault_root is not None
                and not resolved_obs.is_relative_to(self._settings.vault_root.resolve())
            ):
                raise SecurityViolationError(
                    "Project Obsidian folder escapes the configured VAULT_ROOT."
                )

        slug = slugify(clean_name)
        existing_all = self._repo.list_all()
        should_focus = focus or (len(existing_all) == 0)

        try:
            return self._repo.create(
                name=clean_name,
                slug=slug,
                alias=clean_alias,
                repo_path=clean_repo_path,
                obsidian_path=clean_obs_path,
                preferred_adapter=preferred_adapter.strip() or "noop",
                default_branch=clean_branch,
                test_command=test_command.strip(),
                is_focused=should_focus,
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                f"Project with duplicate name, slug, or alias already exists: {clean_name!r}"
            ) from exc

    def list_projects(self) -> list[Project]:
        return self._repo.list_all()

    def get_project(self, identifier: str | int) -> Project:
        project = self._repo.get_by_identifier(identifier)
        if project is None:
            raise NotFoundError(f"Project not found: {identifier!r}")
        return project

    def get_focused_project(self) -> Project | None:
        return self._repo.get_focused()

    def focus_project(self, identifier: str | int) -> Project:
        project = self.get_project(identifier)
        focused = self._repo.set_focus(project.id)
        if focused is None:
            raise NotFoundError(f"Project not found: {identifier!r}")
        return focused

    def resolve_project_repo(self, project: Project) -> Path:
        try:
            return self._settings.resolve_repo_path(project.repo_path)
        except ConfigError as exc:
            raise ValidationError(str(exc)) from exc
