"""Stage 4 tests: Milestone M4 agent question flow, pause/blocked states, and human answer resumption."""

from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest

from app.agents import AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.config import Settings
from app.models import (
    ActorType,
    ExecutionMode,
    RunStatus,
    SessionKind,
    SessionStatus,
    TraceEventType,
    WorkflowType,
    WorkItemKind,
    WorkItemStatus,
)
from app.services import ConflictError, ValidationError
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.sessions import SessionService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


class _QuestioningAdapter(CodingAgentAdapter):
    def __init__(self, questions: list[str]) -> None:
        self.questions = questions

    @property
    def name(self) -> str:
        return "questioner"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        sess_id = request.native_session_id or "sess-q-123"
        return AgentRunResult(
            summary_text="Need clarification from user",
            assistant_messages=["Asking clarification question"],
            native_session_id=sess_id,
            questions=self.questions,
            model_name="questioner-v1",
        )


class _AnsweringConsumerAdapter(CodingAgentAdapter):
    def __init__(self) -> None:
        self.last_prompt: str = ""
        self.last_session_id: str | None = None

    @property
    def name(self) -> str:
        return "consumer"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        self.last_prompt = request.prompt_text
        self.last_session_id = request.native_session_id
        return AgentRunResult(
            summary_text="Finished work after answer",
            assistant_messages=["Proceeding with implementation"],
            native_session_id=request.native_session_id,
            model_name="consumer-v1",
        )


def test_agent_question_pauses_run_session_and_blocks_work_item(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha Questions", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(
        project_id=proj.id, title="Feature with question", kind=WorkItemKind.FEATURE
    )
    wt_svc = WorktreeService(db_conn, settings)
    wi = wt_svc.ensure_worktree(wi.id)

    # Transition work item to IN_PROGRESS
    wi = wi_svc.transition_status(wi.id, WorkItemStatus.READY, actor=ActorType.HUMAN)
    wi = wi_svc.transition_status(wi.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)

    sess_svc = SessionService(db_conn, settings=settings)
    sess = sess_svc.start_session(
        project_id=proj.id,
        work_item_id=wi.id,
        session_kind=SessionKind.CODING,
        working_directory=wi.worktree_path,
        adapter_name="questioner",
    )

    runs = RunService(db_conn, settings=settings)
    run = runs.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        session_id=sess.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        prompt_text="Start coding feature",
        start_immediately=True,
    )

    finished = runs.execute_with_adapter(
        run.id,
        _QuestioningAdapter(["Should we use JSON or SQLite for storing state?"]),
    )

    # 1. Run is PAUSED_ON_USER
    assert finished.status == RunStatus.PAUSED_ON_USER

    # 2. Session is PAUSED
    updated_sess = sess_svc.get_session(sess.id)
    assert updated_sess.status == SessionStatus.PAUSED
    assert updated_sess.native_session_id == "sess-q-123"

    # 3. Work item is BLOCKED_ON_USER
    updated_wi = wi_svc.get_work_item(wi.id)
    assert updated_wi.status == WorkItemStatus.BLOCKED_ON_USER

    # 4. Append-only event was recorded
    events = wi_svc.list_events(wi.id)
    latest_event = events[-1]
    assert latest_event.to_status == WorkItemStatus.BLOCKED_ON_USER
    assert latest_event.actor == ActorType.AGENT

    # 5. Question trace event recorded
    traces = runs.list_traces(run.id)
    q_traces = [t for t in traces if t.event_type == TraceEventType.QUESTION]
    assert len(q_traces) == 1
    assert "JSON or SQLite" in q_traces[0].payload_json


def test_human_answer_resumes_work_item_and_session(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha Answer", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(
        project_id=proj.id, title="Feature with answer", kind=WorkItemKind.FEATURE
    )
    wt_svc = WorktreeService(db_conn, settings)
    wi = wt_svc.ensure_worktree(wi.id)
    wi = wi_svc.transition_status(wi.id, WorkItemStatus.READY, actor=ActorType.HUMAN)
    wi = wi_svc.transition_status(wi.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)

    sess_svc = SessionService(db_conn, settings=settings)
    sess = sess_svc.start_session(
        project_id=proj.id,
        work_item_id=wi.id,
        session_kind=SessionKind.CODING,
        working_directory=wi.worktree_path,
        native_session_id="persistent-native-session-999",
    )

    runs = RunService(db_conn, settings=settings)
    r1 = runs.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        session_id=sess.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        start_immediately=True,
    )
    runs.execute_with_adapter(r1.id, _QuestioningAdapter(["Which library?"]))

    # Now human submits answer and resumes
    consumer = _AnsweringConsumerAdapter()
    resumed_run = runs.submit_answer_and_resume(
        r1.id,
        "Use plain sqlite3 without ORMs",
        adapter=consumer,
    )

    # 1. New run completed
    assert resumed_run.status == RunStatus.COMPLETED
    assert resumed_run.id != r1.id

    # 2. Resumed run executed on the EXACT SAME session and native_session_id!
    assert resumed_run.session_id == sess.id
    assert consumer.last_session_id == "persistent-native-session-999"
    assert "Use plain sqlite3" in consumer.last_prompt

    # 3. Session is back to ACTIVE
    assert sess_svc.get_session(sess.id).status == SessionStatus.ACTIVE

    # 4. Work item is back to IN_PROGRESS
    resumed_wi = wi_svc.get_work_item(wi.id)
    assert resumed_wi.status == WorkItemStatus.IN_PROGRESS

    # 5. Work item event recorded by human actor
    events = wi_svc.list_events(wi.id)
    assert events[-1].to_status == WorkItemStatus.IN_PROGRESS
    assert events[-1].actor == ActorType.HUMAN


def test_invalid_answer_submissions(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha Err", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="Item Err", kind=WorkItemKind.FEATURE
    )
    wt_svc = WorktreeService(db_conn, settings)
    wi = wt_svc.ensure_worktree(wi.id)

    runs = RunService(db_conn, settings=settings)
    r = runs.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
    )
    # Run is QUEUED, not PAUSED_ON_USER
    with pytest.raises(ConflictError, match="expected PAUSED_ON_USER"):
        runs.submit_answer_and_resume(r.id, "Answer to unpaused run")

    # If run was PAUSED_ON_USER but empty answer is provided -> ValidationError
    runs.start_run(r.id)
    runs.execute_with_adapter(r.id, _QuestioningAdapter(["Question?"]))
    assert runs.get_run(r.id).status == RunStatus.PAUSED_ON_USER

    with pytest.raises(ValidationError, match="cannot be empty"):
        runs.submit_answer_and_resume(r.id, "   ")


def test_answer_closes_paused_run_and_startup_repair(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha Close", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(project_id=proj.id, title="Close paused", kind=WorkItemKind.FEATURE)
    wi = WorktreeService(db_conn, settings).ensure_worktree(wi.id)
    wi = wi_svc.transition_status(wi.id, WorkItemStatus.READY, actor=ActorType.HUMAN)
    wi = wi_svc.transition_status(wi.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)
    sess = SessionService(db_conn, settings=settings).start_session(
        project_id=proj.id,
        work_item_id=wi.id,
        session_kind=SessionKind.CODING,
        working_directory=wi.worktree_path,
        native_session_id="native-close-1",
    )
    runs = RunService(db_conn, settings=settings)
    r1 = runs.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        session_id=sess.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        start_immediately=True,
    )
    runs.execute_with_adapter(r1.id, _QuestioningAdapter(["0- or 1-based?"]))
    assert runs.get_run(r1.id).status == RunStatus.PAUSED_ON_USER

    resumed = runs.submit_answer_and_resume(r1.id, "1-based", adapter=_AnsweringConsumerAdapter())
    closed = runs.get_run(r1.id)
    assert closed.status == RunStatus.COMPLETED
    assert f"resumed as Run #{resumed.id}" in closed.summary_text
    assert closed.finished_at

    # Simulate an old DB where the paused run was left open after resuming.
    db_conn.execute("UPDATE runs SET status = 'PAUSED_ON_USER', finished_at = NULL WHERE id = ?", (r1.id,))
    # A paused run with no later run (still waiting for an answer) must be left alone.
    r_wait = runs.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.READ_ONLY,
        start_immediately=True,
    )
    db_conn.execute("UPDATE runs SET status = 'PAUSED_ON_USER' WHERE id = ?", (r_wait.id,))
    db_conn.commit()

    repaired = runs.close_answered_paused_runs()
    assert repaired == [r1.id]
    assert runs.get_run(r1.id).status == RunStatus.COMPLETED
    assert runs.get_run(r_wait.id).status == RunStatus.PAUSED_ON_USER
