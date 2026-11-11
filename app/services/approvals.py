"""Human approval gate with atomic state transitions, vault jail validation, and idempotency."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from app.db import immediate_transaction
from app.models import (
    ActorType,
    Approval,
    ApprovalStatus,
    JsonDict,
    NoteType,
    ProposalType,
    WorkItemKind,
)
from app.repositories.approvals import ApprovalRepository
from app.repositories.projects import ProjectRepository
from app.security import sanitize_payload
from app.services import ConflictError, NotFoundError, ValidationError
from app.services.notes import NoteService
from app.services.obsidian import ObsidianBriefingReader, validate_relative_markdown_path
from app.services.obsidian_writer import ObsidianVaultWriter
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService


class ApprovalService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        max_payload_bytes: int = 16_384,
        vault_root: Path | None = None,
    ) -> None:
        self._conn = conn
        self._max_payload_bytes = max_payload_bytes
        self._vault_root = vault_root.expanduser().resolve() if vault_root is not None else None
        self._projects = ProjectRepository(conn)
        self._repo = ApprovalRepository(conn)
        self._tasks = TaskService(conn)
        self._notes = NoteService(conn)
        self._work_items = WorkItemService(conn)

    def _validate_and_normalize_obsidian_rel_path(self, raw_rel_path: str) -> str:
        clean_rel = validate_relative_markdown_path(raw_rel_path)
        if self._vault_root is not None:
            ObsidianBriefingReader(self._vault_root).resolve_safe_markdown_path(clean_rel)
        return clean_rel

    def _validate_proposal_payload(
        self,
        proposal_type: ProposalType,
        payload: JsonDict,
    ) -> JsonDict:
        if not isinstance(payload, dict):
            raise ValidationError("Approval payload must be a JSON object.")

        normalized_payload = dict(payload)

        if proposal_type in (ProposalType.CREATE_TASK, ProposalType.CREATE_WORK_ITEM):
            title = str(normalized_payload.get("title", "")).strip()
            if not title:
                raise ValidationError(f"{proposal_type} requires a non-empty 'title'.")
            normalized_payload["title"] = title
        elif proposal_type == ProposalType.PROPOSE_PLAN:
            title = str(
                normalized_payload.get("title")
                or normalized_payload.get("objective")
                or normalized_payload.get("description")
                or normalized_payload.get("plan_title")
                or "Implementation Plan"
            ).strip()
            if not title:
                raise ValidationError("propose_plan requires a non-empty 'title'.")
            normalized_payload["title"] = title
            raw_steps = normalized_payload.get("steps")
            if raw_steps is None and "tasks" in normalized_payload:
                raw_steps = normalized_payload.get("tasks")
            if not isinstance(raw_steps, list) or not raw_steps:
                raise ValidationError("propose_plan requires a non-empty list of steps.")
            clean_steps: list[dict[str, object]] = []
            for idx, item in enumerate(raw_steps, start=1):
                st_files_hint: list[str] = []
                st_acceptance = ""
                st_depends_on: list[int] = []
                if isinstance(item, dict):
                    st_title = str(
                        item.get("title")
                        or item.get("step")
                        or item.get("name")
                        or item.get("description")
                        or f"Step {idx}"
                    ).strip()
                    if item.get("title") or item.get("step") or item.get("name"):
                        st_desc = str(item.get("description") or item.get("details") or "").strip()
                    else:
                        st_desc = str(item.get("details") or "").strip()
                    raw_actions = item.get("actions") or []
                    if isinstance(raw_actions, list) and raw_actions:
                        action_strs = [f"- {str(a).strip()}" for a in raw_actions if str(a).strip()]
                        if action_strs:
                            st_desc = (st_desc + "\n" if st_desc else "") + "\n".join(action_strs)
                    raw_hints = item.get("files_hint") or []
                    if isinstance(raw_hints, list):
                        st_files_hint = [str(f).strip() for f in raw_hints if str(f).strip()]
                    st_acceptance = str(
                        item.get("acceptance_criteria") or item.get("acceptance") or ""
                    ).strip()
                    raw_deps = item.get("depends_on") or []
                    if isinstance(raw_deps, list):
                        for d in raw_deps:
                            try:
                                st_depends_on.append(int(d))
                            except (TypeError, ValueError):
                                pass
                elif isinstance(item, str):
                    st_title = (item or "").strip()
                    st_desc = ""
                else:
                    raise ValidationError(f"Invalid step format at index {idx}.")
                if not st_title:
                    raise ValidationError(f"Step {idx} in propose_plan requires a non-empty title.")
                step_entry: dict[str, object] = {"title": st_title, "description": st_desc}
                if st_files_hint:
                    step_entry["files_hint"] = st_files_hint
                if st_acceptance:
                    step_entry["acceptance_criteria"] = st_acceptance
                if st_depends_on:
                    step_entry["depends_on"] = st_depends_on
                clean_steps.append(step_entry)
            normalized_payload["steps"] = clean_steps
        elif proposal_type in (
            ProposalType.WRITE_OBSIDIAN_NOTE,
            ProposalType.APPEND_OBSIDIAN_NOTE,
        ):
            raw_rel_path = str(normalized_payload.get("rel_path", ""))
            content = str(normalized_payload.get("content", ""))
            clean_rel = self._validate_and_normalize_obsidian_rel_path(raw_rel_path)
            if not content.strip():
                raise ValidationError(f"{proposal_type} requires non-empty 'content'.")
            normalized_payload["rel_path"] = clean_rel

        return normalized_payload

    def propose(
        self,
        *,
        project_id: int,
        proposal_type: ProposalType | str,
        payload: JsonDict,
        work_item_id: int | None = None,
        run_id: int | None = None,
    ) -> Approval:
        if self._projects.get_by_id(project_id) is None:
            raise NotFoundError(f"Project {project_id} does not exist.")
        try:
            resolved_type = ProposalType(str(proposal_type))
        except ValueError as exc:
            raise ValidationError(f"Invalid proposal type: {proposal_type!r}") from exc

        validated_payload = self._validate_proposal_payload(resolved_type, payload)
        payload_json, _, truncated = sanitize_payload(
            validated_payload, max_bytes=self._max_payload_bytes
        )
        if truncated:
            raise ValidationError("Proposal payload exceeds maximum allowed size.")

        return self._repo.create(
            project_id=project_id,
            work_item_id=work_item_id,
            run_id=run_id,
            proposal_type=resolved_type,
            payload_json=payload_json,
        )

    def refresh_pending_payload(
        self,
        approval_id: int,
        payload: JsonDict,
        *,
        work_item_id: int | None = None,
    ) -> Approval | None:
        """Replace the payload of a still-PENDING proposal (validated like ``propose``).

        Returns the refreshed approval, or ``None`` if it was already decided (never edits decided rows).
        """
        existing = self.get_approval(approval_id)
        validated = self._validate_proposal_payload(existing.proposal_type, payload)
        payload_json, _, truncated = sanitize_payload(validated, max_bytes=self._max_payload_bytes)
        if truncated:
            raise ValidationError("Proposal payload exceeds maximum allowed size.")
        with immediate_transaction(self._conn):
            if work_item_id is None:
                cur = self._conn.execute(
                    "UPDATE approvals SET payload_json = ? WHERE id = ? AND status = 'PENDING'",
                    (payload_json, approval_id),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE approvals SET payload_json = ?, work_item_id = ? "
                    "WHERE id = ? AND status = 'PENDING'",
                    (payload_json, work_item_id, approval_id),
                )
        if cur.rowcount != 1:
            return None
        return self.get_approval(approval_id)

    def get_approval(self, approval_id: int) -> Approval:
        approval = self._repo.get_by_id(approval_id)
        if approval is None:
            raise NotFoundError(f"Approval {approval_id} not found.")
        return approval

    def list_approvals(
        self,
        project_id: int,
        *,
        status: ApprovalStatus | str | None = None,
    ) -> list[Approval]:
        resolved = ApprovalStatus(str(status)) if status is not None else None
        return self._repo.list_by_project(project_id, status=resolved)

    def approve(
        self,
        approval_id: int,
        *,
        reviewer_note: str = "",
        edited_content: str | None = None,
        edited_payload: JsonDict | None = None,
    ) -> Approval:
        """Atomically approve and execute a PENDING proposal exactly once."""
        with immediate_transaction(self._conn):
            existing = self._repo.get_by_id(approval_id)
            if existing is None:
                raise NotFoundError(f"Approval {approval_id} not found.")

            claimed = self._repo.transition_from_pending(
                approval_id,
                new_status=ApprovalStatus.APPROVED,
                reviewer_note=reviewer_note.strip(),
                mark_executed=True,
            )
            if not claimed:
                raise ConflictError(
                    f"Approval {approval_id} is already {existing.status} and cannot be executed twice."
                )

            payload: JsonDict = json.loads(existing.payload_json)
            has_human_edits = edited_content is not None or edited_payload is not None
            if edited_payload is not None:
                payload.update(edited_payload)
            if edited_content is not None:
                payload["content"] = edited_content

            if has_human_edits:
                validated_payload = self._validate_proposal_payload(
                    existing.proposal_type, payload
                )
                sanitized_json, _, truncated = sanitize_payload(
                    validated_payload, max_bytes=self._max_payload_bytes
                )
                if truncated:
                    raise ValidationError("Edited proposal payload exceeds maximum allowed size.")
                payload = json.loads(sanitized_json)
                self._conn.execute(
                    "UPDATE approvals SET payload_json = ? WHERE id = ?",
                    (sanitized_json, approval_id),
                )

            self._execute_approved(existing, payload)

        updated = self._repo.get_by_id(approval_id)
        assert updated is not None
        return updated

    def reject(self, approval_id: int, *, reviewer_note: str = "") -> Approval:
        """Atomically reject a PENDING proposal; rejects duplicate decisions."""
        with immediate_transaction(self._conn):
            existing = self._repo.get_by_id(approval_id)
            if existing is None:
                raise NotFoundError(f"Approval {approval_id} not found.")

            claimed = self._repo.transition_from_pending(
                approval_id,
                new_status=ApprovalStatus.REJECTED,
                reviewer_note=reviewer_note.strip(),
                mark_executed=False,
            )
            if not claimed:
                raise ConflictError(
                    f"Approval {approval_id} is already {existing.status} and cannot be decided again."
                )

        updated = self._repo.get_by_id(approval_id)
        assert updated is not None
        return updated

    def _execute_approved(self, approval: Approval, payload: JsonDict) -> None:
        if approval.proposal_type == ProposalType.CREATE_TASK:
            self._tasks.create_task(
                project_id=approval.project_id,
                work_item_id=approval.work_item_id,
                title=str(payload["title"]),
                description=str(payload.get("description", "")),
                source_approval_id=approval.id,
            )
        elif approval.proposal_type == ProposalType.CREATE_WORK_ITEM:
            kind = str(payload.get("kind", WorkItemKind.FEATURE))
            self._work_items.create_work_item(
                project_id=approval.project_id,
                title=str(payload["title"]),
                description=str(payload.get("description", "")),
                kind=kind,
                actor=ActorType.HUMAN,
            )
        elif approval.proposal_type == ProposalType.PROPOSE_PLAN:
            plan_title = str(payload.get("title") or payload.get("objective") or "Plan").strip()
            plan_desc = str(payload.get("description") or payload.get("overview") or payload.get("objective") or "").strip()
            if payload.get("replan") and approval.work_item_id is not None:
                from app.models import TaskStatus

                existing_open = self._tasks.list_tasks(
                    approval.project_id,
                    status=TaskStatus.OPEN,
                    work_item_id=approval.work_item_id,
                )
                for open_t in existing_open:
                    self._tasks.update_task_status(open_t.id, TaskStatus.CANCELLED)

            steps = payload.get("steps", [])
            created_task_ids: list[int] = []
            if isinstance(steps, list):
                for step in steps:
                    st_files_hint: list[str] = []
                    st_acceptance = ""
                    resolved_deps: list[int] = []
                    if isinstance(step, dict):
                        st_title = str(step.get("title", "")).strip()
                        st_desc = str(step.get("description", "")).strip()
                        raw_hints = step.get("files_hint") or []
                        if isinstance(raw_hints, list):
                            st_files_hint = [str(f).strip() for f in raw_hints if str(f).strip()]
                        st_acceptance = str(
                            step.get("acceptance_criteria") or step.get("acceptance") or ""
                        ).strip()
                        raw_deps = step.get("depends_on") or []
                        if isinstance(raw_deps, list):
                            for d in raw_deps:
                                try:
                                    d_int = int(d)
                                    if 1 <= d_int <= len(created_task_ids):
                                        resolved_deps.append(created_task_ids[d_int - 1])
                                    else:
                                        resolved_deps.append(d_int)
                                except (TypeError, ValueError):
                                    pass
                    else:
                        st_title = str(step).strip()
                        st_desc = ""
                    if st_title:
                        created_t = self._tasks.create_task(
                            project_id=approval.project_id,
                            work_item_id=approval.work_item_id,
                            title=st_title,
                            description=st_desc,
                            source_approval_id=approval.id,
                            files_hint=st_files_hint,
                            acceptance_criteria=st_acceptance,
                            depends_on=resolved_deps,
                        )
                        created_task_ids.append(created_t.id)
            self._notes.create_note(
                project_id=approval.project_id,
                work_item_id=approval.work_item_id,
                note_type=NoteType.GENERAL,
                title=plan_title,
                content=plan_desc or f"Plan approved with {len(steps)} steps.",
                source_approval_id=approval.id,
            )
            if approval.work_item_id:
                try:
                    from app.models import WorkItemStatus
                    wi = self._work_items.get_work_item(approval.work_item_id)
                    if wi.status in (WorkItemStatus.BACKLOG, WorkItemStatus.PLANNING):
                        self._work_items.transition_status(
                            wi.id,
                            WorkItemStatus.READY,
                            actor=ActorType.HUMAN,
                            reason=f"Plan #{approval.id} approved by human",
                        )
                except Exception:
                    pass
        elif approval.proposal_type in (
            ProposalType.WRITE_OBSIDIAN_NOTE,
            ProposalType.APPEND_OBSIDIAN_NOTE,
        ):
            # Re-verify path jail at approval execution time as defense-in-depth.
            clean_rel = self._validate_and_normalize_obsidian_rel_path(
                str(payload.get("rel_path", ""))
            )
            note_type_raw = str(payload.get("note_type", NoteType.GENERAL))
            title = str(payload.get("title") or clean_rel)
            content = str(payload["content"])
            expected_sha = payload.get("expected_sha256")
            actual_sha = ""

            if self._vault_root is not None:
                writer = ObsidianVaultWriter(self._vault_root)
                if approval.proposal_type == ProposalType.WRITE_OBSIDIAN_NOTE:
                    _, actual_sha = writer.write_note(
                        clean_rel, content, expected_sha256=expected_sha
                    )
                else:
                    _, actual_sha = writer.append_note(
                        clean_rel, content, expected_sha256=expected_sha
                    )

            self._notes.create_note(
                project_id=approval.project_id,
                work_item_id=approval.work_item_id,
                note_type=note_type_raw,
                title=title,
                content=content,
                obsidian_rel_path=clean_rel,
                source_approval_id=approval.id,
                sha256=actual_sha or None,
            )
