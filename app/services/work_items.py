"""Work-item management service, lifecycle state machine, and append-only event log."""

from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

from app.db import immediate_transaction
from app.models import (
    ActorType,
    JsonDict,
    TaskStatus,
    WorkItem,
    WorkItemEvent,
    WorkItemEventType,
    WorkItemKind,
    WorkItemStatus,
    slugify,
    utc_now_iso,
)
from app.repositories.projects import ProjectRepository
from app.repositories.work_items import WorkItemRepository
from app.security import redact_secrets
from app.services import ConflictError, InvalidTransitionError, NotFoundError, ValidationError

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
    ),
    WorkItemStatus.ABANDONED: (
        WorkItemStatus.READY,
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
            resolved_kind = WorkItemKind(str(kind).strip().lower())
        except ValueError as exc:
            raise ValidationError(f"Invalid work item kind: {kind!r}") from exc

        try:
            resolved_actor = ActorType(str(actor))
        except ValueError as exc:
            raise ValidationError(f"Invalid actor: {actor!r}") from exc

        safe_desc, _ = redact_secrets((description or "").strip())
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

            if resolved_target == WorkItemStatus.DONE:
                self._propose_episode_memory_note(updated)

            return updated

    def _propose_episode_memory_note(self, wi: WorkItem) -> None:
        """Auto-propose a structured episodic memory note in Obsidian when a work item is marked DONE."""
        try:
            from app.models import ProposalType
            from app.repositories.approvals import ApprovalRepository
            from app.security import sanitize_payload

            project = self._projects.get_by_id(wi.project_id)
            if project is None:
                return
            obs_prefix = (project.obsidian_path or f"Projects/{project.slug}").strip().strip("/")
            rel_path = f"{obs_prefix}/Episodes/{wi.slug}-episode.md"

            # The richer episodic note is proposed on entering review (DocumentationService); don't duplicate it.
            if self._conn.execute(
                "SELECT 1 FROM approvals WHERE work_item_id = ? AND payload_json LIKE ? LIMIT 1",
                (wi.id, f"%/Episodes/%-wi-{wi.id}-%"),
            ).fetchone():
                return

            task_rows = self._conn.execute(
                "SELECT title, status FROM tasks WHERE work_item_id = ? ORDER BY id ASC",
                (wi.id,),
            ).fetchall()
            run_rows = self._conn.execute(
                "SELECT id, workflow_type, status, summary_text FROM runs WHERE work_item_id = ? ORDER BY id ASC",
                (wi.id,),
            ).fetchall()

            lines = [
                f"# Episode: {wi.title}",
                "",
                f"- **Work Item ID**: #{wi.id}",
                f"- **Kind**: `{wi.kind}`",
                f"- **Branch**: `{wi.branch_name or 'N/A'}`",
                "",
                "## Objective",
                wi.description or wi.title,
                "",
                "## Steps & Tasks",
            ]
            if task_rows:
                for tr in task_rows:
                    lines.append(f"- [{tr['status']}] {tr['title']}")
            else:
                lines.append("- (Single-step execution)")

            lines.extend(["", "## Agent Runs Summary"])
            if run_rows:
                for rr in run_rows:
                    summary = (rr["summary_text"] or "").strip().splitlines()
                    first_line = summary[0] if summary else "Completed"
                    lines.append(f"- Run #{rr['id']} (`{rr['workflow_type']}`, `{rr['status']}`): {first_line}")
            else:
                lines.append("- (No runs recorded)")

            payload = {
                "rel_path": rel_path,
                "title": f"Episode: {wi.title}",
                "note_type": "finding",
                "content": "\n".join(lines),
            }
            payload_json, _, _ = sanitize_payload(payload)
            ApprovalRepository(self._conn).create(
                project_id=wi.project_id,
                work_item_id=wi.id,
                run_id=None,
                proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
                payload_json=payload_json,
            )
        except Exception:
            pass

    def transition_status_flexible(
        self,
        work_item_id: int,
        to_status: WorkItemStatus | str,
        *,
        actor: ActorType | str = ActorType.HUMAN,
        reason: str = "",
    ) -> WorkItem:
        """Human-friendly multi-hop status transition that automatically steps through intermediate states."""
        resolved_target = WorkItemStatus(str(to_status))
        resolved_actor = ActorType(str(actor))
        current = self.get_work_item(work_item_id)
        if current.status == resolved_target:
            return current

        # If direct transition is allowed, execute directly
        if resolved_target in ALLOWED_WORK_ITEM_TRANSITIONS.get(current.status, ()):
            return self.transition_status(
                work_item_id,
                resolved_target,
                actor=resolved_actor,
                reason=reason,
            )

        # Find shortest valid path via BFS in ALLOWED_WORK_ITEM_TRANSITIONS
        import collections

        queue: collections.deque[tuple[WorkItemStatus, list[WorkItemStatus]]] = collections.deque(
            [(current.status, [])]
        )
        visited = {current.status}
        path: list[WorkItemStatus] | None = None
        while queue:
            state, steps = queue.popleft()
            for nxt in self.allowed_transitions_for(state, actor=resolved_actor):
                if nxt == resolved_target:
                    path = [*steps, nxt]
                    break
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append((nxt, [*steps, nxt]))
            if path is not None:
                break

        if not path:
            return self.transition_status(
                work_item_id,
                resolved_target,
                actor=resolved_actor,
                reason=reason,
            )

        item = current
        for step_state in path:
            item = self.transition_status(
                work_item_id,
                step_state,
                actor=resolved_actor,
                reason=reason if step_state == resolved_target else f"Auto-step toward {resolved_target}",
            )
        return item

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

    def reset_work_item_session(
        self,
        work_item_id: int,
        *,
        settings: Any | None = None,
        actor: ActorType | str = ActorType.HUMAN,
    ) -> dict[str, Any]:
        """Completely reset the agent session, tasks, and uncommitted changes for a work item to start fresh."""
        wi = self.get_work_item(work_item_id)
        if wi.status in (WorkItemStatus.DONE, WorkItemStatus.ABANDONED):
            raise ConflictError(
                f"Cannot reset session for work item #{work_item_id} in terminal status {wi.status}."
            )

        now = utc_now_iso()
        # 1. Terminate running processes and mark active/queued write runs as CANCELLED
        active_runs = self._conn.execute(
            "SELECT id FROM runs WHERE work_item_id = ? AND status IN ('RUNNING', 'QUEUED')",
            (work_item_id,),
        ).fetchall()
        from app.services.process_registry import GLOBAL_PROCESS_REGISTRY

        cancelled_run_ids: list[int] = []
        for r_row in active_runs:
            rid = int(r_row["id"])
            GLOBAL_PROCESS_REGISTRY.terminate(rid)
            self._conn.execute(
                "UPDATE runs SET status = 'CANCELLED', error_message = 'Cancelled by session reset', finished_at = ? WHERE id = ?",
                (now, rid),
            )
            cancelled_run_ids.append(rid)

        # 2. End all active and paused CODING sessions for this work item
        sess_rows = self._conn.execute(
            "SELECT id FROM agent_sessions WHERE work_item_id = ? AND session_kind = 'CODING' AND status IN ('ACTIVE', 'PAUSED')",
            (work_item_id,),
        ).fetchall()
        ended_session_ids = [int(r["id"]) for r in sess_rows]
        self._conn.execute(
            "UPDATE agent_sessions SET status = 'ENDED', updated_at = ? WHERE work_item_id = ? AND session_kind = 'CODING' AND status IN ('ACTIVE', 'PAUSED')",
            (now, work_item_id),
        )

        # 3. Reset all tasks for this work item to OPEN
        task_rows = self._conn.execute(
            "SELECT id FROM tasks WHERE work_item_id = ?",
            (work_item_id,),
        ).fetchall()
        reset_task_ids = [int(r["id"]) for r in task_rows]
        if reset_task_ids:
            self._conn.execute(
                "UPDATE tasks SET status = 'OPEN', updated_at = ? WHERE work_item_id = ?",
                (now, work_item_id),
            )

        # 4. Clean dirty worktree files if worktree exists
        discarded_changes = False
        if settings is not None and wi.worktree_path:
            wt_path = Path(wi.worktree_path).resolve()
            if wt_path.exists() and wt_path.is_dir():
                try:
                    from app.services.worktrees import WorktreeService
                    WorktreeService(self._conn, settings).discard_worktree_uncommitted(work_item_id)
                    from app.services.git_info import run_git
                    run_git(wt_path, ["clean", "-fd"])
                    discarded_changes = True
                except Exception:
                    pass

        # 5. If blocked on user, transition back to IN_PROGRESS
        if wi.status == WorkItemStatus.BLOCKED_ON_USER:
            self.transition_status_flexible(
                work_item_id,
                WorkItemStatus.IN_PROGRESS,
                actor=actor,
                reason="Session reset by user to start fresh",
            )

        # 6. Record event
        self._repo.append_event(
            work_item_id=work_item_id,
            event_type=WorkItemEventType.UPDATED,
            actor=ActorType(str(actor)),
            detail={
                "action": "session_reset",
                "ended_sessions": ended_session_ids,
                "cancelled_runs": cancelled_run_ids,
                "reset_tasks": reset_task_ids,
            },
        )

        return {
            "work_item_id": work_item_id,
            "status": "reset",
            "ended_sessions": ended_session_ids,
            "cancelled_runs": cancelled_run_ids,
            "reset_tasks": reset_task_ids,
            "discarded_worktree_changes": discarded_changes,
            "message": f"Session reset: ended {len(ended_session_ids)} session(s), reopened {len(reset_task_ids)} task(s).",
        }
