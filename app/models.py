"""Typed domain models, enums, and identifier helpers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import re
import sqlite3
from typing import Any


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp with microsecond precision."""
    return datetime.now(timezone.utc).isoformat()


_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def slugify(text: str) -> str:
    """Convert arbitrary human text into a safe lowercase kebab-case slug."""
    cleaned = _SLUG_CLEAN_RE.sub("-", text.strip().lower()).strip("-")
    if not cleaned:
        return "item"
    return cleaned[:48].rstrip("-") or "item"


class WorkItemKind(StrEnum):
    FEATURE = "feature"
    BUG = "bug"
    REFACTOR = "refactor"
    RESEARCH = "research"
    DOCS = "docs"


class WorkItemStatus(StrEnum):
    BACKLOG = "BACKLOG"
    PLANNING = "PLANNING"
    READY = "READY"
    IN_PROGRESS = "IN_PROGRESS"
    BLOCKED_ON_USER = "BLOCKED_ON_USER"
    READY_FOR_REVIEW = "READY_FOR_REVIEW"
    DONE = "DONE"
    ABANDONED = "ABANDONED"


class WorkItemEventType(StrEnum):
    CREATED = "created"
    STATUS_CHANGED = "status_changed"
    WORKTREE_ASSIGNED = "worktree_assigned"
    WORKTREE_REMOVED = "worktree_removed"
    UPDATED = "updated"


class ActorType(StrEnum):
    HUMAN = "human"
    SYSTEM = "system"
    AGENT = "agent"


class SessionKind(StrEnum):
    CODING = "CODING"
    RESEARCH = "RESEARCH"


class SessionStatus(StrEnum):
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    ENDED = "ENDED"


class WorkflowType(StrEnum):
    BRIEF = "brief"
    ASK = "ask"
    RESEARCH = "research"
    PLAN = "plan"
    CONTINUE = "continue"
    HANDOFF = "handoff"
    REPLAN = "replan"
    REVIEW = "review"


class ExecutionMode(StrEnum):
    DETERMINISTIC = "DETERMINISTIC"
    READ_ONLY = "READ_ONLY"
    WORKSPACE_WRITE = "WORKSPACE_WRITE"


class RunStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    PAUSED_ON_USER = "PAUSED_ON_USER"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class TraceEventType(StrEnum):
    CONTEXT_PACK = "context_pack"
    ASSISTANT_TEXT = "assistant_text"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    QUESTION = "question"
    PROPOSAL = "proposal"
    GUARDRAIL = "guardrail"
    ERROR = "error"


class TaskStatus(StrEnum):
    OPEN = "OPEN"
    IN_PROGRESS = "IN_PROGRESS"
    DONE = "DONE"
    CANCELLED = "CANCELLED"


class NoteType(StrEnum):
    OVERVIEW = "overview"
    DECISION = "decision"
    FINDING = "finding"
    HANDOFF = "handoff"
    GENERAL = "general"


class ProposalType(StrEnum):
    WRITE_OBSIDIAN_NOTE = "write_obsidian_note"
    APPEND_OBSIDIAN_NOTE = "append_obsidian_note"
    CREATE_TASK = "create_task"
    CREATE_WORK_ITEM = "create_work_item"
    PROPOSE_PLAN = "propose_plan"


class ApprovalStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


@dataclass(frozen=True, slots=True)
class Project:
    id: int
    name: str
    slug: str
    alias: str | None
    repo_path: str
    obsidian_path: str
    preferred_adapter: str
    default_branch: str
    test_command: str
    is_focused: bool
    created_at: str
    updated_at: str
    auto_approve_generated_notes: bool = False

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Project:
        return cls(
            id=int(row["id"]),
            name=str(row["name"]),
            slug=str(row["slug"]),
            alias=str(row["alias"]) if row["alias"] is not None else None,
            repo_path=str(row["repo_path"]),
            obsidian_path=str(row["obsidian_path"]),
            preferred_adapter=str(row["preferred_adapter"]),
            default_branch=str(row["default_branch"]),
            test_command=str(row["test_command"]),
            is_focused=bool(row["is_focused"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            auto_approve_generated_notes=(
                bool(row["auto_approve_generated_notes"])
                if "auto_approve_generated_notes" in row.keys()
                else False
            ),
        )


@dataclass(frozen=True, slots=True)
class WorkItem:
    id: int
    project_id: int
    title: str
    slug: str
    description: str
    kind: WorkItemKind
    status: WorkItemStatus
    branch_name: str | None
    worktree_path: str | None
    created_at: str
    updated_at: str
    pinned_files: tuple[str, ...] = ()

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> WorkItem:
        raw_pinned = "[]"
        if "pinned_files" in row.keys() and row["pinned_files"] is not None:
            raw_pinned = str(row["pinned_files"])
        try:
            import json
            parsed_pinned = tuple(str(x).strip() for x in json.loads(raw_pinned) if str(x).strip())
        except Exception:
            parsed_pinned = ()

        return cls(
            id=int(row["id"]),
            project_id=int(row["project_id"]),
            title=str(row["title"]),
            slug=str(row["slug"]),
            description=str(row["description"]),
            kind=WorkItemKind(str(row["kind"])),
            status=WorkItemStatus(str(row["status"])),
            branch_name=str(row["branch_name"]) if row["branch_name"] is not None else None,
            worktree_path=str(row["worktree_path"]) if row["worktree_path"] is not None else None,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            pinned_files=parsed_pinned,
        )


@dataclass(frozen=True, slots=True)
class WorkItemEvent:
    id: int
    work_item_id: int
    event_type: WorkItemEventType
    from_status: WorkItemStatus | None
    to_status: WorkItemStatus | None
    actor: ActorType
    detail_json: str
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> WorkItemEvent:
        return cls(
            id=int(row["id"]),
            work_item_id=int(row["work_item_id"]),
            event_type=WorkItemEventType(str(row["event_type"])),
            from_status=(
                WorkItemStatus(str(row["from_status"]))
                if row["from_status"] is not None
                else None
            ),
            to_status=(
                WorkItemStatus(str(row["to_status"]))
                if row["to_status"] is not None
                else None
            ),
            actor=ActorType(str(row["actor"])),
            detail_json=str(row["detail_json"]),
            created_at=str(row["created_at"]),
        )


@dataclass(frozen=True, slots=True)
class AgentSession:
    id: int
    project_id: int
    work_item_id: int | None
    session_kind: SessionKind
    adapter_name: str
    native_session_id: str | None
    status: SessionStatus
    working_directory: str
    created_at: str
    updated_at: str
    rolling_summary: str = ""

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> AgentSession:
        keys = row.keys()
        return cls(
            id=int(row["id"]),
            project_id=int(row["project_id"]),
            work_item_id=int(row["work_item_id"]) if row["work_item_id"] is not None else None,
            session_kind=SessionKind(str(row["session_kind"])),
            adapter_name=str(row["adapter_name"]),
            native_session_id=(
                str(row["native_session_id"])
                if row["native_session_id"] is not None
                else None
            ),
            status=SessionStatus(str(row["status"])),
            working_directory=str(row["working_directory"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            rolling_summary=str(row["rolling_summary"] or "") if "rolling_summary" in keys else "",
        )


@dataclass(frozen=True, slots=True)
class Run:
    id: int
    project_id: int
    work_item_id: int | None
    session_id: int | None
    workflow_type: WorkflowType
    execution_mode: ExecutionMode
    status: RunStatus
    adapter_name: str
    model_name: str
    working_directory: str
    prompt_text: str
    summary_text: str
    prompt_tokens: int | None
    completion_tokens: int | None
    duration_ms: int | None
    error_message: str | None
    started_at: str | None
    finished_at: str | None
    created_at: str
    task_id: int | None = None
    attempt: int = 1
    max_attempts: int = 1
    idempotency_key: str | None = None
    lease_owner: str | None = None
    heartbeat_at: str | None = None
    run_token_hash: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Run:
        keys = row.keys()
        return cls(
            id=int(row["id"]),
            project_id=int(row["project_id"]),
            work_item_id=int(row["work_item_id"]) if row["work_item_id"] is not None else None,
            session_id=int(row["session_id"]) if row["session_id"] is not None else None,
            workflow_type=WorkflowType(str(row["workflow_type"])),
            execution_mode=ExecutionMode(str(row["execution_mode"])),
            status=RunStatus(str(row["status"])),
            adapter_name=str(row["adapter_name"]),
            model_name=str(row["model_name"]),
            working_directory=str(row["working_directory"]),
            prompt_text=str(row["prompt_text"]),
            summary_text=str(row["summary_text"]),
            prompt_tokens=(
                int(row["prompt_tokens"]) if row["prompt_tokens"] is not None else None
            ),
            completion_tokens=(
                int(row["completion_tokens"]) if row["completion_tokens"] is not None else None
            ),
            duration_ms=int(row["duration_ms"]) if row["duration_ms"] is not None else None,
            error_message=(
                str(row["error_message"]) if row["error_message"] is not None else None
            ),
            started_at=str(row["started_at"]) if row["started_at"] is not None else None,
            finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
            created_at=str(row["created_at"]),
            task_id=(
                int(row["task_id"])
                if "task_id" in keys and row["task_id"] is not None
                else None
            ),
            attempt=int(row["attempt"]) if "attempt" in keys and row["attempt"] is not None else 1,
            max_attempts=(
                int(row["max_attempts"])
                if "max_attempts" in keys and row["max_attempts"] is not None
                else 1
            ),
            idempotency_key=(
                str(row["idempotency_key"])
                if "idempotency_key" in keys and row["idempotency_key"] is not None
                else None
            ),
            lease_owner=(
                str(row["lease_owner"])
                if "lease_owner" in keys and row["lease_owner"] is not None
                else None
            ),
            heartbeat_at=(
                str(row["heartbeat_at"])
                if "heartbeat_at" in keys and row["heartbeat_at"] is not None
                else None
            ),
            run_token_hash=(
                str(row["run_token_hash"])
                if "run_token_hash" in keys and row["run_token_hash"] is not None
                else None
            ),
        )


@dataclass(frozen=True, slots=True)
class TraceEvent:
    id: int
    run_id: int
    seq: int
    event_type: TraceEventType
    payload_json: str
    redacted: bool
    truncated: bool
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> TraceEvent:
        return cls(
            id=int(row["id"]),
            run_id=int(row["run_id"]),
            seq=int(row["seq"]),
            event_type=TraceEventType(str(row["event_type"])),
            payload_json=str(row["payload_json"]),
            redacted=bool(row["redacted"]),
            truncated=bool(row["truncated"]),
            created_at=str(row["created_at"]),
        )


@dataclass(frozen=True, slots=True)
class Task:
    id: int
    project_id: int
    work_item_id: int | None
    title: str
    description: str
    status: TaskStatus
    source_approval_id: int | None
    created_at: str
    updated_at: str
    files_hint: tuple[str, ...] = ()
    acceptance_criteria: str = ""
    depends_on: tuple[int, ...] = ()

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Task:
        import json

        keys = row.keys()
        parsed_files: tuple[str, ...] = ()
        if "files_hint_json" in keys and row["files_hint_json"]:
            try:
                parsed_files = tuple(
                    str(x).strip()
                    for x in json.loads(str(row["files_hint_json"]))
                    if str(x).strip()
                )
            except Exception:
                parsed_files = ()

        parsed_deps: tuple[int, ...] = ()
        if "depends_on_json" in keys and row["depends_on_json"]:
            try:
                parsed_deps = tuple(
                    int(x) for x in json.loads(str(row["depends_on_json"]))
                )
            except Exception:
                parsed_deps = ()

        acc_crit = (
            str(row["acceptance_criteria"] or "")
            if "acceptance_criteria" in keys
            else ""
        )
        return cls(
            id=int(row["id"]),
            project_id=int(row["project_id"]),
            work_item_id=int(row["work_item_id"]) if row["work_item_id"] is not None else None,
            title=str(row["title"]),
            description=str(row["description"]),
            status=TaskStatus(str(row["status"])),
            source_approval_id=(
                int(row["source_approval_id"])
                if row["source_approval_id"] is not None
                else None
            ),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            files_hint=parsed_files,
            acceptance_criteria=acc_crit,
            depends_on=parsed_deps,
        )


@dataclass(frozen=True, slots=True)
class Note:
    id: int
    project_id: int
    work_item_id: int | None
    note_type: NoteType
    title: str
    obsidian_rel_path: str
    content: str
    sha256: str
    source_approval_id: int | None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Note:
        return cls(
            id=int(row["id"]),
            project_id=int(row["project_id"]),
            work_item_id=int(row["work_item_id"]) if row["work_item_id"] is not None else None,
            note_type=NoteType(str(row["note_type"])),
            title=str(row["title"]),
            obsidian_rel_path=str(row["obsidian_rel_path"]),
            content=str(row["content"]),
            sha256=str(row["sha256"]),
            source_approval_id=(
                int(row["source_approval_id"])
                if row["source_approval_id"] is not None
                else None
            ),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )


@dataclass(frozen=True, slots=True)
class Approval:
    id: int
    project_id: int
    work_item_id: int | None
    run_id: int | None
    proposal_type: ProposalType
    status: ApprovalStatus
    payload_json: str
    reviewer_note: str
    created_at: str
    decided_at: str | None
    executed_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Approval:
        return cls(
            id=int(row["id"]),
            project_id=int(row["project_id"]),
            work_item_id=int(row["work_item_id"]) if row["work_item_id"] is not None else None,
            run_id=int(row["run_id"]) if row["run_id"] is not None else None,
            proposal_type=ProposalType(str(row["proposal_type"])),
            status=ApprovalStatus(str(row["status"])),
            payload_json=str(row["payload_json"]),
            reviewer_note=str(row["reviewer_note"]),
            created_at=str(row["created_at"]),
            decided_at=str(row["decided_at"]) if row["decided_at"] is not None else None,
            executed_at=str(row["executed_at"]) if row["executed_at"] is not None else None,
        )


@dataclass(frozen=True, slots=True)
class PRReviewComment:
    id: int
    work_item_id: int
    file_path: str
    line_number: int
    diff_side: str
    comment_text: str
    created_at: str
    updated_at: str
    resolved: int = 0

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> PRReviewComment:
        return cls(
            id=int(row["id"]),
            work_item_id=int(row["work_item_id"]),
            file_path=str(row["file_path"]),
            line_number=int(row["line_number"]),
            diff_side=str(row["diff_side"]),
            comment_text=str(row["comment_text"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            resolved=int(row["resolved"]) if "resolved" in row.keys() else 0,
        )


@dataclass(frozen=True, slots=True)
class Span:
    id: int
    trace_id: str
    span_id: str
    parent_span_id: str | None
    run_id: int
    work_item_id: int | None
    name: str
    kind: str
    status_code: str
    start_time_unix_nano: int
    end_time_unix_nano: int | None
    duration_ms: int | None
    attributes_json: str
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Span:
        return cls(
            id=int(row["id"]),
            trace_id=str(row["trace_id"]),
            span_id=str(row["span_id"]),
            parent_span_id=str(row["parent_span_id"]) if row["parent_span_id"] is not None else None,
            run_id=int(row["run_id"]),
            work_item_id=int(row["work_item_id"]) if row["work_item_id"] is not None else None,
            name=str(row["name"]),
            kind=str(row["kind"]),
            status_code=str(row["status_code"]),
            start_time_unix_nano=int(row["start_time_unix_nano"]),
            end_time_unix_nano=(
                int(row["end_time_unix_nano"]) if row["end_time_unix_nano"] is not None else None
            ),
            duration_ms=int(row["duration_ms"]) if row["duration_ms"] is not None else None,
            attributes_json=str(row["attributes_json"]),
            created_at=str(row["created_at"]),
        )


@dataclass(frozen=True, slots=True)
class EvalRun:
    id: int
    suite_name: str
    case_name: str
    adapter_name: str
    model_name: str
    prompt_version: str
    passed: bool
    plan_valid: bool
    scope_adherent: bool
    tool_correct: bool
    attempts_used: int
    prompt_tokens: int | None
    completion_tokens: int | None
    duration_ms: int | None
    trajectory_json: str
    error_text: str | None
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> EvalRun:
        return cls(
            id=int(row["id"]),
            suite_name=str(row["suite_name"]),
            case_name=str(row["case_name"]),
            adapter_name=str(row["adapter_name"]),
            model_name=str(row["model_name"]),
            prompt_version=str(row["prompt_version"]),
            passed=bool(row["passed"]),
            plan_valid=bool(row["plan_valid"]),
            scope_adherent=bool(row["scope_adherent"]),
            tool_correct=bool(row["tool_correct"]),
            attempts_used=int(row["attempts_used"]),
            prompt_tokens=int(row["prompt_tokens"]) if row["prompt_tokens"] is not None else None,
            completion_tokens=(
                int(row["completion_tokens"]) if row["completion_tokens"] is not None else None
            ),
            duration_ms=int(row["duration_ms"]) if row["duration_ms"] is not None else None,
            trajectory_json=str(row["trajectory_json"]),
            error_text=str(row["error_text"]) if row["error_text"] is not None else None,
            created_at=str(row["created_at"]),
        )


@dataclass(frozen=True, slots=True)
class HandoffPacket:
    id: int
    project_id: int
    work_item_id: int | None
    run_id: int | None
    from_role: str
    to_role: str
    from_adapter: str
    to_adapter: str
    summary: str
    open_questions_json: str
    artifacts_json: str
    source_approval_id: int | None
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> HandoffPacket:
        return cls(
            id=int(row["id"]),
            project_id=int(row["project_id"]),
            work_item_id=int(row["work_item_id"]) if row["work_item_id"] is not None else None,
            run_id=int(row["run_id"]) if row["run_id"] is not None else None,
            from_role=str(row["from_role"]),
            to_role=str(row["to_role"]),
            from_adapter=str(row["from_adapter"]),
            to_adapter=str(row["to_adapter"]),
            summary=str(row["summary"]),
            open_questions_json=str(row["open_questions_json"]),
            artifacts_json=str(row["artifacts_json"]),
            source_approval_id=(
                int(row["source_approval_id"]) if row["source_approval_id"] is not None else None
            ),
            created_at=str(row["created_at"]),
        )


JsonDict = dict[str, Any]
