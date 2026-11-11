"""Operational task and note services."""

from __future__ import annotations

from collections.abc import Sequence
import sqlite3

from app.models import Note, NoteType, Task, TaskStatus
from app.repositories.notes import NoteRepository
from app.repositories.projects import ProjectRepository
from app.repositories.tasks import TaskRepository
from app.security import redact_secrets
from app.services import NotFoundError, ValidationError


class TaskService:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._projects = ProjectRepository(conn)
        self._repo = TaskRepository(conn)

    def create_task(
        self,
        *,
        project_id: int,
        title: str,
        description: str = "",
        work_item_id: int | None = None,
        source_approval_id: int | None = None,
        files_hint: Sequence[str] = (),
        acceptance_criteria: str = "",
        depends_on: Sequence[int] = (),
    ) -> Task:
        clean_title = title.strip()
        if not clean_title:
            raise ValidationError("Task title cannot be empty.")
        if self._projects.get_by_id(project_id) is None:
            raise NotFoundError(f"Project {project_id} does not exist.")
        return self._repo.create(
            project_id=project_id,
            title=clean_title,
            description=(description or "").strip(),
            work_item_id=work_item_id,
            source_approval_id=source_approval_id,
            files_hint=files_hint,
            acceptance_criteria=acceptance_criteria,
            depends_on=depends_on,
        )

    def get_task(self, task_id: int) -> Task:
        task = self._repo.get_by_id(task_id)
        if task is None:
            raise NotFoundError(f"Task {task_id} not found.")
        return task

    def list_tasks(
        self,
        project_id: int,
        *,
        status: TaskStatus | str | None = None,
        work_item_id: int | None = None,
    ) -> list[Task]:
        resolved = TaskStatus(str(status)) if status is not None else None
        return self._repo.list_by_project(project_id, status=resolved, work_item_id=work_item_id)

    def update_task_status(self, task_id: int, status: TaskStatus | str) -> Task:
        try:
            resolved = TaskStatus(str(status))
        except ValueError as exc:
            raise ValidationError(f"Invalid task status: {status!r}") from exc
        updated = self._repo.update_status(task_id, resolved)
        if updated is None:
            raise NotFoundError(f"Task {task_id} not found.")
        return updated


class NoteService:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._projects = ProjectRepository(conn)
        self._repo = NoteRepository(conn)

    def create_note(
        self,
        *,
        project_id: int,
        title: str,
        note_type: NoteType | str = NoteType.GENERAL,
        content: str = "",
        obsidian_rel_path: str = "",
        work_item_id: int | None = None,
        source_approval_id: int | None = None,
        sha256: str | None = None,
    ) -> Note:
        clean_title = title.strip()
        if not clean_title:
            raise ValidationError("Note title cannot be empty.")
        if self._projects.get_by_id(project_id) is None:
            raise NotFoundError(f"Project {project_id} does not exist.")
        try:
            resolved_type = NoteType(str(note_type))
        except ValueError as exc:
            raise ValidationError(f"Invalid note type: {note_type!r}") from exc

        safe_content, _ = redact_secrets(content)
        return self._repo.create(
            project_id=project_id,
            title=clean_title,
            note_type=resolved_type,
            content=safe_content,
            obsidian_rel_path=obsidian_rel_path.strip(),
            work_item_id=work_item_id,
            source_approval_id=source_approval_id,
            sha256=sha256,
        )

    def get_note(self, note_id: int) -> Note:
        note = self._repo.get_by_id(note_id)
        if note is None:
            raise NotFoundError(f"Note {note_id} not found.")
        return note

    def list_notes(
        self,
        project_id: int,
        *,
        note_type: NoteType | str | None = None,
    ) -> list[Note]:
        resolved = NoteType(str(note_type)) if note_type is not None else None
        return self._repo.list_by_project(project_id, note_type=resolved)

    def search_notes_fts(
        self,
        project_id: int,
        query: str,
        *,
        limit: int = 5,
    ) -> list[Note]:
        return self._repo.search_fts(project_id, query, limit=limit)
