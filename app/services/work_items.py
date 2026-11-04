"""Work-item management service, lifecycle state machine, and append-only event log."""

from __future__ import annotations

import sqlite3

from app.db import immediate_transaction
from app.models import (
    ActorType,
    JsonDict,
    WorkItem,
    WorkItemEvent,
    WorkItemEventType,
    WorkItemKind,
    WorkItemStatus,
    slugify,
)
from app.repositories.projects import ProjectRepository
from app.repositories.work_items import WorkItemRepository
from app.security import redact_secrets
from app.services import InvalidTransitionError, NotFoundError, ValidationError

ALLOWED_WORK_ITEM_TRANSITIONS: dict[WorkItemStatus, tuple[WorkItemStatus, ...]] = {
    WorkItemStatus.BACKLOG: (
        WorkItemStatus.PLANNING,
        WorkItemStatus.READY,
        WorkItemStatus.ABANDONED,
    ),
    WorkItemStatus.PLANNING: (
        WorkItemStatus.READY,
        WorkItemStatus.BLOCKED_ON_USER,
        WorkItemStatus.BACKLOG,
        WorkItemStatus.ABANDONED,
    ),
    WorkItemStatus.READY: (
        WorkItemStatus.IN_PROGRESS,
        WorkItemStatus.PLANNING,
        WorkItemStatus.ABANDONED,
    ),
    WorkItemStatus.IN_PROGRESS: (
        WorkItemStatus.BLOCKED_ON_USER,
        WorkItemStatus.READY_FOR_REVIEW,
        WorkItemStatus.READY,
        WorkItemStatus.ABANDONED,
    ),
    WorkItemStatus.BLOCKED_ON_USER: (
        WorkItemStatus.IN_PROGRESS,
        WorkItemStatus.PLANNING,
        WorkItemStatus.READY,
        WorkItemStatus.ABANDONED,
    ),
    WorkItemStatus.READY_FOR_REVIEW: (
        WorkItemStatus.DONE,
        WorkItemStatus.IN_PROGRESS,
        WorkItemStatus.ABANDONED,
    ),
    WorkItemStatus.DONE: (
        WorkItemStatus.READY,
        WorkItemStatus.IN_PROGRESS,
    ),
    WorkItemStatus.ABANDONED: (
        WorkItemStatus.READY,
        WorkItemStatus.IN_PROGRESS,
    ),
}


class WorkItemService:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._projects = ProjectRepository(conn)
        self._repo = WorkItemRepository(conn)

    @staticmethod
    def allowed_transitions_for(
        status: WorkItemStatus | str,
        *,
        actor: ActorType | str = ActorType.HUMAN,
    ) -> tuple[WorkItemStatus, ...]:
        resolved_status = WorkItemStatus(str(status))
        resolved_actor = ActorType(str(actor))
        candidates = ALLOWED_WORK_ITEM_TRANSITIONS[resolved_status]
        if resolved_actor != ActorType.HUMAN:
            if resolved_status in (WorkItemStatus.DONE, WorkItemStatus.ABANDONED):
                return ()
            return tuple(s for s in candidates if s != WorkItemStatus.DONE)
        return candidates

    def create_work_item(
        self,
        *,
        project_id: int,
        title: str,
        description: str = "",
        kind: WorkItemKind | str = WorkItemKind.FEATURE,
        actor: ActorType | str = ActorType.HUMAN,
    ) -> WorkItem:
        clean_title = title.strip()
        if not clean_title:
            raise ValidationError("Work item title cannot be empty.")

        if self._projects.get_by_id(project_id) is None:
            raise NotFoundError(f"Project {project_id} does not exist.")

        try:
            resolved_kind = WorkItemKind(str(kind))
        except ValueError as exc:
            raise ValidationError(f"Invalid work item kind: {kind!r}") from exc

        try:
            resolved_actor = ActorType(str(actor))
        except ValueError as exc:
            raise ValidationError(f"Invalid actor: {actor!r}") from exc

        safe_desc, _ = redact_secrets(description.strip())
        slug = slugify(clean_title)
        with immediate_transaction(self._conn):
            item = self._repo.create(
                project_id=project_id,
                title=clean_title,
                slug=slug,
                description=safe_desc,
                kind=resolved_kind,
                status=WorkItemStatus.BACKLOG,
            )
            self._repo.append_event(
                work_item_id=item.id,
                event_type=WorkItemEventType.CREATED,
                actor=resolved_actor,
                from_status=None,
                to_status=WorkItemStatus.BACKLOG,
                detail={"title": clean_title, "kind": str(resolved_kind)},
            )
        return item

    def pin_file(self, work_item_id: int, file_path: str) -> WorkItem:
        item = self.get_work_item(work_item_id)
        cleaned = file_path.strip().replace("\\", "/").lstrip("/")
        if not cleaned:
            raise ValidationError("File path cannot be empty.")
        if ".." in cleaned:
            raise ValidationError("Path traversal is forbidden.")
        cur = list(item.pinned_files)
        if cleaned not in cur:
            cur.append(cleaned)
        updated = self._repo.update_pinned_files(work_item_id, cur)
        assert updated is not None
        return updated

    def unpin_file(self, work_item_id: int, file_path: str) -> WorkItem:
        item = self.get_work_item(work_item_id)
        cleaned = file_path.strip().replace("\\", "/").lstrip("/")
        cur = [f for f in item.pinned_files if f != cleaned]
        updated = self._repo.update_pinned_files(work_item_id, cur)
        assert updated is not None
        return updated

    def transition_status(
        self,
        work_item_id: int,
        to_status: WorkItemStatus | str,
        *,
        actor: ActorType | str = ActorType.HUMAN,
        reason: str = "",
    ) -> WorkItem:
        try:
            resolved_target = WorkItemStatus(str(to_status))
        except ValueError as exc:
            raise ValidationError(f"Invalid target work item status: {to_status!r}") from exc

        try:
            resolved_actor = ActorType(str(actor))
        except ValueError as exc:
            raise ValidationError(f"Invalid actor: {actor!r}") from exc

        with immediate_transaction(self._conn):
            current = self.get_work_item(work_item_id)
            if current.status == resolved_target:
                raise InvalidTransitionError(
                    f"Work item {work_item_id} is already in status {current.status}."
                )

            allowed = ALLOWED_WORK_ITEM_TRANSITIONS[current.status]
            if resolved_target not in allowed:
                raise InvalidTransitionError(
                    f"Invalid work-item transition: {current.status} -> {resolved_target}."
                )

            if resolved_target == WorkItemStatus.DONE and resolved_actor != ActorType.HUMAN:
                raise InvalidTransitionError(
                    "Never mark a work item DONE automatically; only a human may confirm DONE."
                )

            if current.status in (WorkItemStatus.DONE, WorkItemStatus.ABANDONED) and resolved_actor != ActorType.HUMAN:
                raise InvalidTransitionError(
                    "Only a human actor may reopen a DONE or ABANDONED work item."
                )

            updated = self._repo.update_status(work_item_id, resolved_target)
            assert updated is not None

            detail: JsonDict = {}
            if reason.strip():
                safe_reason, _ = redact_secrets(reason.strip())
                detail["reason"] = safe_reason

            self._repo.append_event(
                work_item_id=work_item_id,
                event_type=WorkItemEventType.STATUS_CHANGED,
                actor=resolved_actor,
                from_status=current.status,
                to_status=resolved_target,
                detail=detail,
            )
            return updated

    def record_worktree_assignment(
        self,
        work_item_id: int,
        *,
        branch_name: str,
        worktree_path: str,
        actor: ActorType | str = ActorType.HUMAN,
    ) -> WorkItem:
        resolved_actor = ActorType(str(actor))
        with immediate_transaction(self._conn):
            current = self.get_work_item(work_item_id)
            updated = self._repo.update_worktree(
                work_item_id,
                branch_name=branch_name,
                worktree_path=worktree_path,
            )
            assert updated is not None
            self._repo.append_event(
                work_item_id=work_item_id,
                event_type=WorkItemEventType.WORKTREE_ASSIGNED,
                actor=resolved_actor,
                from_status=current.status,
                to_status=current.status,
                detail={"branch_name": branch_name, "worktree_path": worktree_path},
            )
            return updated

    def record_worktree_removal(
        self,
        work_item_id: int,
        *,
        actor: ActorType | str = ActorType.HUMAN,
        discarded: bool = False,
    ) -> WorkItem:
        resolved_actor = ActorType(str(actor))
        with immediate_transaction(self._conn):
            current = self.get_work_item(work_item_id)
            prev_branch = current.branch_name
            prev_path = current.worktree_path
            updated = self._repo.update_worktree(
                work_item_id,
                branch_name=current.branch_name,
                worktree_path=None,
            )
            assert updated is not None
            self._repo.append_event(
                work_item_id=work_item_id,
                event_type=WorkItemEventType.WORKTREE_REMOVED,
                actor=resolved_actor,
                from_status=current.status,
                to_status=current.status,
                detail={
                    "branch_name": prev_branch,
                    "removed_worktree_path": prev_path,
                    "discarded": discarded,
                },
            )
            return updated

    def get_work_item(self, work_item_id: int) -> WorkItem:
        item = self._repo.get_by_id(work_item_id)
        if item is None:
            raise NotFoundError(f"Work item {work_item_id} not found.")
        return item

    def list_work_items(
        self,
        project_id: int,
        *,
        status: WorkItemStatus | str | None = None,
    ) -> list[WorkItem]:
        resolved_status: WorkItemStatus | None = None
        if status is not None:
            try:
                resolved_status = WorkItemStatus(str(status))
            except ValueError as exc:
                raise ValidationError(f"Invalid work item status: {status!r}") from exc
        return self._repo.list_by_project(project_id, status=resolved_status)

    def list_events(self, work_item_id: int) -> list[WorkItemEvent]:
        self.get_work_item(work_item_id)
        return self._repo.list_events(work_item_id)
