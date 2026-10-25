"""Stage 2 tests: project, work-item, approval, run, session, task, note, trace, and adapter services."""

from __future__ import annotations

import json
import sqlite3

import pytest

from app.agents import AgentProposal, AgentRunRequest, AgentRunResult, CodingAgentAdapter, NoopAgentAdapter
from app.config import Settings
from app.models import (
    ApprovalStatus,
    ExecutionMode,
    NoteType,
    ProposalType,
    RunStatus,
    SessionKind,
    SessionStatus,
    TaskStatus,
    TraceEventType,
    WorkflowType,
)
from app.services import ConflictError, SecurityViolationError, ValidationError
from app.services.approvals import ApprovalService
from app.services.notes import NoteService
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.sessions import SessionService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService


class _ProposingAdapter(CodingAgentAdapter):
    @property
    def name(self) -> str:
        return "test-proposer"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        return AgentRunResult(
            summary_text="Proposed a task with api_key=sk-proj-1234567890abcdefghij",
            assistant_messages=["Bearer supersecrettokenvalue12345"],
            native_session_id="native-42",
            proposals=[
                AgentProposal(
                    proposal_type=ProposalType.CREATE_TASK,
                    payload={
                        "title": "Follow-up check",
                        "description": "token=ghp_1234567890abcdefghijklmnopqrstuv",
                    },
                )
            ],
            questions=["Should we support Python 3.12+ config?"],
            prompt_tokens=15,
            completion_tokens=25,
        )


def test_project_service_registry_focus_and_vault_jail(
    db_conn: sqlite3.Connection, settings: Settings
) -> None:
    svc = ProjectService(db_conn, settings)
    p1 = svc.register_project(
        name="Alpha Companion",
        alias="alpha",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Alpha",
    )
    # First registered project auto-focuses
    assert p1.is_focused is True
    assert svc.get_focused_project() == p1

    p2 = svc.register_project(
        name="Beta Service",
        alias="beta",
        repo_path="$CODE_ROOT/beta-app",
        focus=False,
    )
    assert p2.is_focused is False
    assert svc.get_focused_project() == p1

    focused = svc.focus_project("beta")
    assert focused.id == p2.id
    assert svc.get_project("alpha").is_focused is False

    # Duplicate alias or name fails
    with pytest.raises(ConflictError):
        svc.register_project(name="Alpha Companion", repo_path="$CODE_ROOT/other")

    # Vault escape in project registration fails
    with pytest.raises(SecurityViolationError):
        svc.register_project(
            name="Escape Project",
            repo_path="$CODE_ROOT/escape",
            obsidian_path="../../OutsideVault",
        )


def test_session_service_concurrency_rules(
    db_conn: sqlite3.Connection, settings: Settings
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha"
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="Build worktrees"
    )
    sess_svc = SessionService(db_conn)

    # CODING requires work_item_id and working_directory
    with pytest.raises(ValidationError):
        sess_svc.start_session(project_id=proj.id, session_kind=SessionKind.CODING)

    s1 = sess_svc.start_session(
        project_id=proj.id,
        work_item_id=wi.id,
        session_kind=SessionKind.CODING,
        working_directory="/tmp/wt-alpha-1",
    )
    assert s1.status == SessionStatus.ACTIVE

    # Second active CODING session for same work item is rejected
    with pytest.raises(ConflictError):
        sess_svc.start_session(
            project_id=proj.id,
            work_item_id=wi.id,
            session_kind=SessionKind.CODING,
            working_directory="/tmp/wt-alpha-1",
        )

    # Parallel RESEARCH sessions are allowed
    r1 = sess_svc.start_session(
        project_id=proj.id, work_item_id=wi.id, session_kind=SessionKind.RESEARCH
    )
    r2 = sess_svc.start_session(
        project_id=proj.id, work_item_id=wi.id, session_kind=SessionKind.RESEARCH
    )
    assert r1.id != r2.id

    # Ending s1 permits starting a new CODING session
    sess_svc.end_session(s1.id)
    s2 = sess_svc.start_session(
        project_id=proj.id,
        work_item_id=wi.id,
        session_kind=SessionKind.CODING,
        working_directory="/tmp/wt-alpha-1",
    )
    assert s2.status == SessionStatus.ACTIVE


def test_approvals_atomic_single_execution_and_duplicate_rejection(
    db_conn: sqlite3.Connection, settings: Settings
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha"
    )
    approvals = ApprovalService(db_conn)
    tasks = TaskService(db_conn)
    work_items = WorkItemService(db_conn)
    notes = NoteService(db_conn)

    # Propose task creation (with secret in description to verify redaction)
    ap_task = approvals.propose(
        project_id=proj.id,
        proposal_type=ProposalType.CREATE_TASK,
        payload={
            "title": "Add Host header check",
            "description": "secret=mySuperSecretValue999",
        },
    )
    assert "[REDACTED]" in ap_task.payload_json
    assert "mySuperSecretValue999" not in ap_task.payload_json

    approved = approvals.approve(ap_task.id, reviewer_note="LGTM")
    assert approved.status == ApprovalStatus.APPROVED
    assert approved.executed_at is not None

    created_tasks = tasks.list_tasks(proj.id)
    assert len(created_tasks) == 1
    assert created_tasks[0].source_approval_id == ap_task.id

    # Duplicate approve or reject must fail and NEVER create a second task
    with pytest.raises(ConflictError):
        approvals.approve(ap_task.id)
    with pytest.raises(ConflictError):
        approvals.reject(ap_task.id)
    assert len(tasks.list_tasks(proj.id)) == 1

    # Propose work item creation
    ap_wi = approvals.propose(
        project_id=proj.id,
        proposal_type=ProposalType.CREATE_WORK_ITEM,
        payload={"title": "Refactor CLI", "kind": "refactor"},
    )
    approvals.approve(ap_wi.id)
    assert len(work_items.list_work_items(proj.id)) == 1

    # Propose Obsidian note (stored in SQLite notes only in M1; vault untouched)
    ap_note = approvals.propose(
        project_id=proj.id,
        proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
        payload={
            "rel_path": "Projects/Alpha/Decisions.md",
            "title": "Decision 1",
            "note_type": NoteType.DECISION,
            "content": "# Decision\nKeep Obsidian read-only in M1.",
        },
    )
    approvals.approve(ap_note.id)
    assert len(notes.list_notes(proj.id)) == 1
    assert not (settings.vault_root / "Projects/Alpha/Decisions.md").exists()  # type: ignore[operator]

    # Rejection creates nothing and blocks re-decision
    ap_rej = approvals.propose(
        project_id=proj.id,
        proposal_type=ProposalType.CREATE_TASK,
        payload={"title": "Unwanted task"},
    )
    rejected = approvals.reject(ap_rej.id, reviewer_note="Not needed")
    assert rejected.status == ApprovalStatus.REJECTED
    with pytest.raises(ConflictError):
        approvals.approve(ap_rej.id)
    assert len(tasks.list_tasks(proj.id)) == 1


def test_runs_concurrency_noop_adapter_and_trace_redaction_truncation(
    db_conn: sqlite3.Connection, settings: Settings
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha"
    )
    wi1 = WorkItemService(db_conn).create_work_item(project_id=proj.id, title="WI 1")
    wi2 = WorkItemService(db_conn).create_work_item(project_id=proj.id, title="WI 2")
    sess = SessionService(db_conn).start_session(
        project_id=proj.id,
        work_item_id=wi1.id,
        session_kind=SessionKind.CODING,
        working_directory="/tmp/wt-1",
    )

    runs = RunService(db_conn, trace_payload_max_bytes=512)

    # Active WORKSPACE_WRITE run locks both work_item_id and working_directory
    active_write = runs.create_run(
        project_id=proj.id,
        work_item_id=wi1.id,
        session_id=sess.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        working_directory="/tmp/wt-1",
        start_immediately=True,
    )
    with pytest.raises(ConflictError):
        runs.create_run(
            project_id=proj.id,
            work_item_id=wi1.id,
            workflow_type=WorkflowType.CONTINUE,
            execution_mode=ExecutionMode.WORKSPACE_WRITE,
            working_directory="/tmp/wt-other",
            start_immediately=True,
        )
    with pytest.raises(ConflictError):
        runs.create_run(
            project_id=proj.id,
            work_item_id=wi2.id,
            workflow_type=WorkflowType.CONTINUE,
            execution_mode=ExecutionMode.WORKSPACE_WRITE,
            working_directory="/tmp/wt-1",
            start_immediately=True,
        )

    # Parallel READ_ONLY runs succeed even while WORKSPACE_WRITE is active
    ro1 = runs.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.ASK,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="How does schema work?",
    )
    done_ro1 = runs.execute_with_adapter(ro1.id, NoopAgentAdapter())
    assert done_ro1.status == RunStatus.COMPLETED

    # Oversized + secret trace event is redacted and truncated
    big_trace = runs.record_trace(
        active_write.id,
        TraceEventType.TOOL_RESULT,
        {
            "api_key": "sk-1234567890abcdefghijklmnop",
            "blob": "x" * 2000,
        },
    )
    assert big_trace.redacted is True
    assert big_trace.truncated is True
    assert len(big_trace.payload_json.encode("utf-8")) <= 512
    assert "sk-1234567890" not in big_trace.payload_json
    parsed = json.loads(big_trace.payload_json)
    assert parsed["_truncated"] is True

    # Execute custom adapter producing questions and proposals
    runs.cancel_run(active_write.id)
    prop_run = runs.create_run(
        project_id=proj.id,
        work_item_id=wi1.id,
        session_id=sess.id,
        workflow_type=WorkflowType.PLAN,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Propose tasks",
    )
    paused = runs.execute_with_adapter(prop_run.id, _ProposingAdapter())
    assert paused.status == RunStatus.PAUSED_ON_USER
    assert "[REDACTED]" in paused.summary_text
    assert SessionService(db_conn).get_session(sess.id).native_session_id == "native-42"

    pending_approvals = ApprovalService(db_conn).list_approvals(
        proj.id, status=ApprovalStatus.PENDING
    )
    assert len(pending_approvals) == 1
