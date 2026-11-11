"""Tests for native folder picker, environment roots settings, plan & implement workflow, and worktree sync with main."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
from unittest.mock import patch

import pytest

from app.agents.noop import NoopAgentAdapter
from app.config import Settings
from app.models import (
    ActorType,
    ApprovalStatus,
    ExecutionMode,
    ProposalType,
    WorkflowType,
    WorkItemStatus,
)
from app.services.approvals import ApprovalService
from app.services.folder_picker import pick_folder_native
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


def _git_run(cwd: Path, *args: str) -> None:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        shell=False,
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.returncode == 0


def test_pick_folder_native_mocked(tmp_path: Path) -> None:
    test_dir = tmp_path / "my_code"
    test_dir.mkdir(parents=True, exist_ok=True)

    with patch("tkinter.Tk"), patch("tkinter.filedialog.askdirectory", return_value=str(test_dir)):
        result = pick_folder_native("Select Dir", initial_dir=str(tmp_path))
        assert result == str(test_dir.resolve())

    with patch("tkinter.Tk"), patch("tkinter.filedialog.askdirectory", return_value=""):
        result = pick_folder_native("Select Dir")
        assert result is None


def test_propose_plan_and_1click_implement(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="PlanProject", repo_path="$CODE_ROOT/alpha-app", preferred_adapter="noop"
    )
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(project_id=proj.id, title="Implement User Auth")
    assert wi.status == WorkItemStatus.BACKLOG

    # 1. Propose Plan (triggers read-only plan run)
    if wi.status == WorkItemStatus.BACKLOG:
        wi = wi_svc.transition_status(
            wi.id, WorkItemStatus.PLANNING, actor=ActorType.HUMAN, reason="Planning initiated"
        )
    assert wi.status == WorkItemStatus.PLANNING

    runs_svc = RunService(
        db_conn,
        trace_payload_max_bytes=settings.trace_payload_max_bytes,
        settings=settings,
    )
    plan_run = runs_svc.create_run(
        project_id=wi.project_id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.PLAN,
        execution_mode=ExecutionMode.READ_ONLY,
        adapter_name="noop",
        working_directory=str(temp_git_repo),
        prompt_text=f"Propose plan for #{wi.id}: {wi.title}",
    )
    executed_plan = runs_svc.execute_with_adapter(plan_run.id, NoopAgentAdapter())
    assert executed_plan.status.name == "COMPLETED"

    # 2. Simulate Plan Proposal in Approval Queue
    approvals = ApprovalService(db_conn, vault_root=settings.vault_root)
    ap = approvals.propose(
        project_id=proj.id,
        work_item_id=wi.id,
        proposal_type=ProposalType.PROPOSE_PLAN,
        payload={
            "title": "Auth Implementation Plan",
            "steps": [
                {"title": "Step 1: Database token table", "description": "Add migration"},
                {"title": "Step 2: Sign-in handler", "description": "Add route"},
            ],
        },
    )
    approved = approvals.approve(ap.id, reviewer_note="Plan approved by human")
    assert approved.status == ApprovalStatus.APPROVED

    # Verify tasks were atomically created
    tasks = TaskService(db_conn).list_tasks(proj.id, work_item_id=wi.id)
    assert len(tasks) == 2

    # 3. 1-Click Implement Plan:
    # State transitions to IN_PROGRESS, worktree allocated, and WORKSPACE_WRITE run dispatched
    # Plan approval already moved the item to READY; the implement flow must be idempotent.
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.READY
    wi = wi_svc.transition_status_flexible(
        wi.id, WorkItemStatus.READY, actor=ActorType.HUMAN, reason="Plan approved"
    )
    assert wi.status == WorkItemStatus.READY
    wi = wi_svc.transition_status(
        wi.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN, reason="Implementation started"
    )
    wt_svc = WorktreeService(db_conn, settings)
    wi = wt_svc.ensure_worktree(wi.id)
    assert wi.worktree_path is not None
    assert Path(wi.worktree_path).exists()

    task_steps = "\n".join(f"- {t.title}: {t.description}" for t in tasks)
    impl_run = runs_svc.create_run(
        project_id=wi.project_id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        adapter_name="noop",
        working_directory=wi.worktree_path,
        prompt_text=f"Implement #{wi.id}: {wi.title}\n\nTasks:\n{task_steps}",
    )
    executed_impl = runs_svc.execute_with_adapter(impl_run.id, NoopAgentAdapter())
    assert executed_impl.status.name == "COMPLETED"


def test_worktree_sync_with_main_and_conflict_handling(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="SyncProj", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, settings)

    wi = wi_svc.create_work_item(project_id=proj.id, title="Feature Branch")
    wi = wt_svc.ensure_worktree(wi.id)
    wt_path = Path(wi.worktree_path)  # type: ignore[arg-type]

    # Commit a new file on main (primary repo)
    (temp_git_repo / "main_feature.txt").write_text("from main\n", encoding="utf-8")
    _git_run(temp_git_repo, "add", "main_feature.txt")
    _git_run(temp_git_repo, "-c", "user.name=Main", "-c", "user.email=m@local", "commit", "-m", "Commit on main")

    # Before sync, worktree diff should show behind_commits == 1
    diff_before = wt_svc.get_worktree_diff(wi.id)
    assert diff_before["behind_commits"] == 1

    # Perform Sync with Main
    sync_res = wt_svc.sync_worktree_with_main(wi.id)
    assert sync_res["success"] is True
    assert sync_res["has_conflict"] is False

    # Verify main_feature.txt is now in the worktree
    assert (wt_path / "main_feature.txt").exists()

    # Behind commits should now be 0
    diff_after = wt_svc.get_worktree_diff(wi.id)
    assert diff_after["behind_commits"] == 0
