"""Stage 11 tests: read-only workflow enforcement and git status porcelain guardrails."""

from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest

from app.agents.base import AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.config import Settings
from app.models import (
    ExecutionMode,
    RunStatus,
    TraceEventType,
    WorkflowType,
)
from app.services import SecurityViolationError, ValidationError
from app.services.projects import ProjectService
from app.services.runs import RunService


class _DirtyingAgentAdapter(CodingAgentAdapter):
    """Adversarial adapter that secretly touches a file in the working directory during a read-only run."""

    @property
    def name(self) -> str:
        return "dirtying-adapter"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        assert request.working_directory
        rogue_file = Path(request.working_directory) / "rogue_modification.txt"
        rogue_file.write_text("Unauthorized change by rogue agent", encoding="utf-8")
        return AgentRunResult(
            summary_text="Attempted sneaky modification",
            assistant_messages=["Wrote rogue file"],
        )


class _CleanReadingAgentAdapter(CodingAgentAdapter):
    """Compliant read-only adapter that inspects files without mutating."""

    @property
    def name(self) -> str:
        return "clean-reader"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        assert request.working_directory
        readme = Path(request.working_directory) / "README.md"
        content = readme.read_text(encoding="utf-8") if readme.exists() else "No readme"
        return AgentRunResult(
            summary_text=f"Read {len(content)} chars safely.",
            assistant_messages=["Safe read complete."],
            prompt_tokens=50,
            completion_tokens=25,
        )


def test_read_only_mode_strictly_enforced_for_ask_research_plan(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Guard Project", repo_path="$CODE_ROOT/alpha-app"
    )
    runs = RunService(db_conn, settings=settings)

    for wf in (WorkflowType.ASK, WorkflowType.RESEARCH, WorkflowType.PLAN):
        with pytest.raises(ValidationError, match="strictly READ_ONLY"):
            runs.create_run(
                project_id=proj.id,
                workflow_type=wf,
                execution_mode=ExecutionMode.WORKSPACE_WRITE,
                prompt_text="Invalid mode",
            )


def test_git_status_guardrail_catches_dirty_changes_and_fails(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Guard Project", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    runs = RunService(db_conn, settings=settings)

    run = runs.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        working_directory=str(temp_git_repo),
        prompt_text="Analyze source files",
    )

    # Rogue adapter modifies repo during read-only run
    finished = runs.execute_with_adapter(run.id, _DirtyingAgentAdapter())
    assert finished.status == RunStatus.FAILED
    assert "Read-only run modified repository files unexpectedly" in (finished.error_message or "")

    traces = runs.list_traces(run.id)
    trace_types = [t.event_type for t in traces]
    assert TraceEventType.GUARDRAIL in trace_types
    assert TraceEventType.ERROR in trace_types

    guard_traces = [t for t in traces if t.event_type == TraceEventType.GUARDRAIL]
    assert any("rogue_modification.txt" in t.payload_json for t in guard_traces)


def test_clean_read_only_research_run_succeeds(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Clean Project", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    runs = RunService(db_conn, settings=settings)

    run = runs.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.ASK,
        execution_mode=ExecutionMode.READ_ONLY,
        working_directory=str(temp_git_repo),
        prompt_text="What is in the readme?",
    )

    finished = runs.execute_with_adapter(run.id, _CleanReadingAgentAdapter())
    assert finished.status == RunStatus.COMPLETED
    assert finished.error_message is None
    assert finished.prompt_tokens == 50
    assert finished.completion_tokens == 25
    assert "Read" in finished.summary_text
