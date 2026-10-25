"""Agent session service enforcing single active CODING session per work item."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from app.config import ConfigError, Settings, expand_configured_path, normalize_working_directory
from app.db import immediate_transaction
from app.models import AgentSession, SessionKind, SessionStatus, WorkItemKind
from app.repositories.projects import ProjectRepository
from app.repositories.sessions import SessionRepository
from app.repositories.work_items import WorkItemRepository
from app.services import ConflictError, NotFoundError, SecurityViolationError, ValidationError

CODING_WORK_ITEM_KINDS = frozenset(
    {WorkItemKind.FEATURE, WorkItemKind.BUG, WorkItemKind.REFACTOR}
)


class SessionService:
    def __init__(self, conn: sqlite3.Connection, settings: Settings | None = None) -> None:
        self._conn = conn
        self._settings = settings
        self._projects = ProjectRepository(conn)
        self._work_items = WorkItemRepository(conn)
        self._repo = SessionRepository(conn)

    def start_session(
        self,
        *,
        project_id: int,
        session_kind: SessionKind | str,
        adapter_name: str = "noop",
        work_item_id: int | None = None,
        working_directory: str = "",
        native_session_id: str | None = None,
    ) -> AgentSession:
        project = self._projects.get_by_id(project_id)
        if project is None:
            raise NotFoundError(f"Project {project_id} does not exist.")

        try:
            resolved_kind = SessionKind(str(session_kind))
        except ValueError as exc:
            raise ValidationError(f"Invalid session kind: {session_kind!r}") from exc

        clean_adapter = adapter_name.strip()
        if not clean_adapter:
            raise ValidationError("Adapter name cannot be empty.")

        if work_item_id is not None:
            wi = self._work_items.get_by_id(work_item_id)
            if wi is None or wi.project_id != project_id:
                raise NotFoundError(
                    f"Work item {work_item_id} does not belong to project {project_id}."
                )
            if resolved_kind == SessionKind.CODING and wi.kind not in CODING_WORK_ITEM_KINDS:
                raise ValidationError(
                    f"CODING sessions are restricted to coding work items (feature, bug, refactor); "
                    f"work item {work_item_id} has kind {wi.kind!r}."
                )

        normalized_dir = normalize_working_directory(working_directory)
        if resolved_kind == SessionKind.CODING:
            if work_item_id is None:
                raise ValidationError("A CODING session requires a work_item_id.")
            if not normalized_dir:
                raise ValidationError("A CODING session requires an isolated working_directory.")

            try:
                code_root = self._settings.code_root if self._settings is not None else None
                repo_path = expand_configured_path(project.repo_path, code_root=code_root).resolve()
                cand_path = Path(normalized_dir).resolve()
                if cand_path == repo_path or cand_path.is_relative_to(repo_path):
                    raise SecurityViolationError(
                        "CODING session working directory cannot be the primary repository root."
                    )
            except ConfigError:
                pass

        try:
            with immediate_transaction(self._conn):
                if resolved_kind == SessionKind.CODING and work_item_id is not None:
                    active = self._repo.get_active_coding_for_work_item(work_item_id)
                    if active is not None:
                        raise ConflictError(
                            f"Work item {work_item_id} already has active CODING session {active.id}."
                        )
                return self._repo.create(
                    project_id=project_id,
                    work_item_id=work_item_id,
                    session_kind=resolved_kind,
                    adapter_name=clean_adapter,
                    native_session_id=native_session_id,
                    status=SessionStatus.ACTIVE,
                    working_directory=normalized_dir,
                )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                f"Active CODING session already exists for work item {work_item_id}."
            ) from exc

    def get_session(self, session_id: int) -> AgentSession:
        session = self._repo.get_by_id(session_id)
        if session is None:
            raise NotFoundError(f"Session {session_id} not found.")
        return session

    def pause_session(self, session_id: int) -> AgentSession:
        session = self.get_session(session_id)
        if session.status == SessionStatus.ENDED:
            raise ConflictError(f"Cannot pause ended session {session_id}.")
        updated = self._repo.update_status(session_id, SessionStatus.PAUSED)
        assert updated is not None
        return updated

    def resume_session(
        self,
        session_id: int,
        *,
        native_session_id: str | None = None,
    ) -> AgentSession:
        session = self.get_session(session_id)
        if session.status == SessionStatus.ENDED:
            raise ConflictError(f"Cannot resume ended session {session_id}.")
        try:
            with immediate_transaction(self._conn):
                if (
                    session.session_kind == SessionKind.CODING
                    and session.work_item_id is not None
                    and session.status != SessionStatus.ACTIVE
                ):
                    active = self._repo.get_active_coding_for_work_item(session.work_item_id)
                    if active is not None and active.id != session.id:
                        raise ConflictError(
                            f"Work item {session.work_item_id} already has active CODING session {active.id}."
                        )
                updated = self._repo.update_status(
                    session_id,
                    SessionStatus.ACTIVE,
                    native_session_id=native_session_id,
                )
                assert updated is not None
                return updated
        except sqlite3.IntegrityError as exc:
            raise ConflictError("Active CODING session conflict on resume.") from exc

    def end_session(self, session_id: int) -> AgentSession:
        self.get_session(session_id)
        updated = self._repo.update_status(session_id, SessionStatus.ENDED)
        assert updated is not None
        return updated

    def list_sessions(self, project_id: int) -> list[AgentSession]:
        return self._repo.list_by_project(project_id)
