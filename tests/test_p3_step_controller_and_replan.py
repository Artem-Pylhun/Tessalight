"""Tests for Phase P3: StepController (ACT -> OBSERVE -> DECIDE), Reflection, Scope Guardrails & Replanning."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import subprocess
import sys
import pytest

from app.agents.base import AgentProposal, AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.config import Settings
from app.models import ProposalType, TaskStatus, TraceEventType, WorkflowType
from app.services import ConflictError
from app.services.approvals import ApprovalService
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.step_controller import StepController
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService


def test_p3_task_dependency_dag_enforced(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    """Verify depends_on prevents running Step 2 before Step 1 is DONE."""
    proj = ProjectService(db_conn, settings).register_project(
        name="P3DepProj",
        repo_path="$CODE_ROOT/alpha-app",
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id,
        title="Ordered Feature",
        kind="feature",
    )
    approvals = ApprovalService(db_conn, vault_root=settings.vault_root)
    prop = approvals.propose(
        project_id=proj.id,
        work_item_id=wi.id,
        proposal_type=ProposalType.PROPOSE_PLAN,
        payload={
            "title": "Two Step DAG Plan",
            "steps": [
                {
                    "title": "Create schema",
                    "files_hint": ["schema.py"],
                    "acceptance_criteria": "schema.py exists",
                },
                {
                    "title": "Build service on schema",
                    "files_hint": ["service.py"],
                    "depends_on": [1],
                },
            ],
        },
    )
    approvals.approve(prop.id)

    tasks = TaskService(db_conn).list_tasks(proj.id, work_item_id=wi.id)
    assert len(tasks) == 2
    t1, t2 = tasks[0], tasks[1]
    assert list(t1.files_hint) == ["schema.py"]
    assert t1.acceptance_criteria == "schema.py exists"
    assert list(t2.depends_on) == [t1.id]

    controller = StepController(db_conn, settings)
    with pytest.raises(ConflictError, match="prerequisite task"):
        controller.execute_task_with_verification(
            wi.id,
            t2.id,
            _SimpleWriteAdapter("service.py", "x = 1\n"),
            verify_with_tests=False,
        )


class _SimpleWriteAdapter(CodingAgentAdapter):
    name = "simple_writer"

    def __init__(self, rel_path: str, content: str) -> None:
        self._rel_path = rel_path
        self._content = content

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        target = Path(request.working_directory) / self._rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self._content, encoding="utf-8")
        return AgentRunResult(summary_text=f"Wrote {self._rel_path}")


class _ReflectiveCoderAdapter(CodingAgentAdapter):
    """Writes buggy code on attempt 1, then fixes it on attempt 2 when reflection feedback is present."""

    name = "reflective_coder"

    def __init__(self) -> None:
        self.prompts_seen: list[str] = []

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        self.prompts_seen.append(request.prompt_text)
        wt = Path(request.working_directory)
        if "REFLECTION FROM PREVIOUS ATTEMPT" in request.prompt_text:
            (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            return AgentRunResult(summary_text="Fixed calc.py after inspecting test failure")
        else:
            # First attempt: also touch an out-of-scope file and write buggy calc.py
            (wt / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            (wt / "out_of_scope.py").write_text("bad = True\n", encoding="utf-8")
            return AgentRunResult(summary_text="Initial attempt at calc.py")


def test_p3_step_controller_reflects_on_test_failure_and_scope_violation(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    """Verify ACT -> OBSERVE -> DECIDE catches scope violations and test failures, then succeeds on retry."""
    (temp_git_repo / "calc.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    (temp_git_repo / "test_calc.py").write_text(
        "from calc import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=temp_git_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add calc and test"], cwd=temp_git_repo, check=True, capture_output=True)

    proj = ProjectService(db_conn, settings).register_project(
        name="P3ReflectProj",
        repo_path="$CODE_ROOT/alpha-app",
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id,
        title="Implement add",
        kind="feature",
    )
    task = TaskService(db_conn).create_task(
        project_id=proj.id,
        work_item_id=wi.id,
        title="Implement add(a, b) in calc.py",
        files_hint=["calc.py"],
        acceptance_criteria="test_calc.py passes",
    )

    adapter = _ReflectiveCoderAdapter()
    controller = StepController(db_conn, settings)
    outcome = controller.execute_task_with_verification(
        wi.id,
        task.id,
        adapter,
        max_attempts=3,
        verify_with_tests=True,
        custom_test_command="python -m pytest -q",
    )

    assert outcome.status == "DONE"
    assert outcome.attempts_used == 2
    assert outcome.test_passed is True
    assert len(outcome.run_ids) == 2

    # First run must have recorded a GUARDRAIL trace for out_of_scope.py and reverted it
    first_traces = RunService(db_conn, settings=settings).list_traces(outcome.run_ids[0])
    assert any(t.event_type == TraceEventType.GUARDRAIL for t in first_traces)

    updated_wi = WorkItemService(db_conn).get_work_item(wi.id)
    assert updated_wi.worktree_path is not None
    assert not (Path(updated_wi.worktree_path) / "out_of_scope.py").exists()

    # Second prompt must include reflection feedback
    assert "REFLECTION FROM PREVIOUS ATTEMPT" in adapter.prompts_seen[1]
    assert "out_of_scope.py" in adapter.prompts_seen[1]

    # Task is now DONE
    assert TaskService(db_conn).get_task(task.id).status == TaskStatus.DONE


class _AlwaysFailThenReplanAdapter(CodingAgentAdapter):
    name = "fail_and_replan"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        if request.workflow_type == WorkflowType.REPLAN:
            return AgentRunResult(
                summary_text="Proposing revised plan after test failures",
                proposals=[
                    AgentProposal(
                        proposal_type=ProposalType.PROPOSE_PLAN,
                        payload={
                            "title": "Revised Recovery Plan",
                            "replan": True,
                            "steps": [
                                {"title": "Revised Step A", "files_hint": ["calc.py"]},
                                {"title": "Revised Step B", "files_hint": ["calc.py"], "depends_on": [1]},
                            ],
                        },
                    )
                ],
            )
        wt = Path(request.working_directory)
        (wt / "calc.py").write_text("def add(a, b):\n    return -999\n", encoding="utf-8")
        return AgentRunResult(summary_text="Still broken implementation")


def test_p3_exhausted_retries_trigger_replan_and_cancel_superseded_tasks(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    """Verify exhausting max_attempts keeps task OPEN, runs REPLAN, and approving replan cancels old OPEN tasks."""
    (temp_git_repo / "calc.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    (temp_git_repo / "test_calc.py").write_text(
        "from calc import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=temp_git_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=temp_git_repo, check=True, capture_output=True)

    proj = ProjectService(db_conn, settings).register_project(
        name="P3ReplanProj",
        repo_path="$CODE_ROOT/alpha-app",
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id,
        title="Broken Step Item",
        kind="feature",
    )
    task_svc = TaskService(db_conn)
    old_task = task_svc.create_task(
        project_id=proj.id,
        work_item_id=wi.id,
        title="Flawed Initial Step",
        files_hint=["calc.py"],
    )

    controller = StepController(db_conn, settings)
    outcome = controller.execute_task_with_verification(
        wi.id,
        old_task.id,
        _AlwaysFailThenReplanAdapter(),
        max_attempts=2,
        verify_with_tests=True,
        custom_test_command="python -m pytest -q",
    )

    assert outcome.status == "REPLAN_TRIGGERED"
    assert outcome.attempts_used == 2
    assert outcome.replan_run_id is not None
    # Old task remains OPEN (not marked DONE)
    assert task_svc.get_task(old_task.id).status == TaskStatus.OPEN

    # Approve the replan proposal generated by the REPLAN run
    approvals = ApprovalService(db_conn, vault_root=settings.vault_root)
    pending = approvals.list_approvals(proj.id, status="PENDING")
    assert len(pending) == 1
    assert pending[0].run_id == outcome.replan_run_id
    approvals.approve(pending[0].id)

    # Old OPEN task is now CANCELLED, and 2 new OPEN tasks exist
    assert task_svc.get_task(old_task.id).status == TaskStatus.CANCELLED
    open_tasks = task_svc.list_tasks(proj.id, status=TaskStatus.OPEN, work_item_id=wi.id)
    assert [t.title for t in open_tasks] == ["Revised Step A", "Revised Step B"]
