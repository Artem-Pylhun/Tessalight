"""Stage 3 tests: Milestone M4 worktree-bound coding sessions, isolation, and Hermes session resume."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import subprocess

import pytest

from app.agents import AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.agents.hermes import HermesCLIAdapter
from app.config import Settings
from app.models import ExecutionMode, SessionKind, SessionStatus, WorkflowType, WorkItemKind
from app.services import ConflictError, SecurityViolationError, ValidationError
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.sessions import SessionService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


class _MockResumeTrackingAdapter(CodingAgentAdapter):
    def __init__(self) -> None:
        self.recorded_requests: list[AgentRunRequest] = []

    @property
    def name(self) -> str:
        return "mock-resume-tracker"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        self.recorded_requests.append(request)
        sess_id = request.native_session_id or "adapter-session-abc123"
        return AgentRunResult(
            summary_text=f"Executed with session {sess_id}",
            assistant_messages=["Turn complete."],
            native_session_id=sess_id,
            prompt_tokens=50,
            completion_tokens=25,
            model_name="mock-tracker",
        )


def test_coding_run_requires_and_ensures_worktree(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha Coding", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="Implement Feature X", kind=WorkItemKind.FEATURE
    )

    runs = RunService(db_conn, settings=settings)
    # create_run without working_directory automatically ensures the worktree!
    run = runs.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
    )
    assert run.working_directory != ""
    assert Path(run.working_directory).exists()
    assert f"wi-{wi.id}-{wi.slug}" in run.working_directory

    # The work item record has been updated with worktree path and branch
    updated_wi = WorkItemService(db_conn).get_work_item(wi.id)
    assert updated_wi.worktree_path is not None
    assert Path(updated_wi.worktree_path).resolve() == Path(run.working_directory).resolve()
    assert updated_wi.branch_name == f"wi/{wi.id}-{wi.slug}"

    # Primary repo checkout remains on default branch 'main'
    primary_branch = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=str(temp_git_repo),
        shell=False,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert primary_branch == "main"


def test_non_coding_work_items_cannot_have_workspace_write_or_coding_session(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha Guard", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_research = WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="Research caching", kind=WorkItemKind.RESEARCH
    )
    wi_docs = WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="Document API", kind=WorkItemKind.DOCS
    )

    runs = RunService(db_conn, settings=settings)
    sess_svc = SessionService(db_conn, settings=settings)

    # WORKSPACE_WRITE rejected for RESEARCH and DOCS
    with pytest.raises(ValidationError, match="coding work items"):
        runs.create_run(
            project_id=proj.id,
            work_item_id=wi_research.id,
            workflow_type=WorkflowType.CONTINUE,
            execution_mode=ExecutionMode.WORKSPACE_WRITE,
        )

    with pytest.raises(ValidationError, match="coding work items"):
        runs.create_run(
            project_id=proj.id,
            work_item_id=wi_docs.id,
            workflow_type=WorkflowType.CONTINUE,
            execution_mode=ExecutionMode.WORKSPACE_WRITE,
        )

    # CODING session rejected for RESEARCH and DOCS
    with pytest.raises(ValidationError, match="coding work items"):
        sess_svc.start_session(
            project_id=proj.id,
            work_item_id=wi_research.id,
            session_kind=SessionKind.CODING,
            working_directory=str(temp_git_repo),
        )


def test_coding_run_and_session_reject_primary_repo_root(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha Jail", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="Feature Bug", kind=WorkItemKind.BUG
    )

    runs = RunService(db_conn, settings=settings)
    sess_svc = SessionService(db_conn, settings=settings)

    # Explicitly trying to run WORKSPACE_WRITE in primary repo root raises SecurityViolationError
    with pytest.raises(SecurityViolationError, match="outside the primary repository"):
        runs.create_run(
            project_id=proj.id,
            work_item_id=wi.id,
            workflow_type=WorkflowType.CONTINUE,
            execution_mode=ExecutionMode.WORKSPACE_WRITE,
            working_directory=str(temp_git_repo),
        )

    # Trying to start a CODING session targeting primary repo root raises SecurityViolationError
    with pytest.raises(SecurityViolationError, match="cannot be the primary repository root"):
        sess_svc.start_session(
            project_id=proj.id,
            work_item_id=wi.id,
            session_kind=SessionKind.CODING,
            working_directory=str(temp_git_repo),
        )


def test_session_resume_preserves_native_session_id_across_continue_turns(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha Resume", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="Multi-turn feature", kind=WorkItemKind.FEATURE
    )

    # Create session
    sess_svc = SessionService(db_conn, settings=settings)
    wt_svc = WorktreeService(db_conn, settings)
    wi = wt_svc.ensure_worktree(wi.id)
    assert wi.worktree_path is not None

    sess = sess_svc.start_session(
        project_id=proj.id,
        work_item_id=wi.id,
        session_kind=SessionKind.CODING,
        working_directory=wi.worktree_path,
        adapter_name="hermes",
    )

    runs = RunService(db_conn, settings=settings)
    adapter = _MockResumeTrackingAdapter()

    # Turn 1
    r1 = runs.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        session_id=sess.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        prompt_text="Turn 1 instruction",
        start_immediately=True,
    )
    finished_r1 = runs.execute_with_adapter(r1.id, adapter)
    assert finished_r1.status.value == "COMPLETED"

    # Adapter recorded Turn 1 with no initial native_session_id
    assert adapter.recorded_requests[0].native_session_id is None

    # Agent session has been updated with adapter-generated native_session_id
    updated_sess = sess_svc.get_session(sess.id)
    assert updated_sess.native_session_id == "adapter-session-abc123"

    # Turn 2: continue run auto-picks the session and passes native_session_id
    r2 = runs.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        prompt_text="Turn 2 instruction",
        start_immediately=True,
    )
    assert r2.session_id == sess.id

    finished_r2 = runs.execute_with_adapter(r2.id, adapter)
    assert finished_r2.status.value == "COMPLETED"

    # Adapter recorded Turn 2 with the EXACT native_session_id from Turn 1!
    assert adapter.recorded_requests[1].native_session_id == "adapter-session-abc123"


def test_hermes_cli_adapter_offline_fallback() -> None:
    adapter = HermesCLIAdapter(executable="nonexistent-hermes-binary-xyz")
    res = adapter.execute(
        AgentRunRequest(
            project_id=1,
            workflow_type=WorkflowType.CONTINUE,
            execution_mode=ExecutionMode.WORKSPACE_WRITE,
            working_directory=".",
            prompt_text="Test prompt",
            native_session_id="existing-hermes-sess-456",
        )
    )
    assert res.native_session_id == "existing-hermes-sess-456"
    assert "Simulated turn" in res.summary_text
