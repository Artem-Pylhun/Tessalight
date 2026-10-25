"""Stage 10 tests for RunWorker: concurrency semaphore, parallel read-only, write exclusivity, cancellation, and restart recovery."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import threading
import time

import pytest

from app.agents.base import AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.config import Settings
from app.db import connect_db, init_db
from app.models import (
    ActorType,
    ExecutionMode,
    RunStatus,
    TraceEventType,
    WorkflowType,
    WorkItemKind,
    WorkItemStatus,
)
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.worker import RunWorker
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


class _BlockingTestAdapter(CodingAgentAdapter):
    def __init__(self, block_seconds: float = 0.5) -> None:
        self.block_seconds = block_seconds
        self.active_count = 0
        self.max_observed_active = 0
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return "blocking-test"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        with self._lock:
            self.active_count += 1
            if self.active_count > self.max_observed_active:
                self.max_observed_active = self.active_count

        try:
            time.sleep(self.block_seconds)
        finally:
            with self._lock:
                self.active_count -= 1

        return AgentRunResult(
            summary_text="Finished blocking test",
            assistant_messages=["Done"],
        )


def test_concurrency_semaphore_limits_parallel_runs(
    db_conn: sqlite3.Connection,
    settings: Settings,
) -> None:
    # Configure max_concurrent_runs = 2
    test_settings = Settings(
        data_dir=settings.data_dir,
        db_path=settings.db_path,
        worktrees_dir=settings.worktrees_dir,
        code_root=settings.code_root,
        vault_root=settings.vault_root,
        max_concurrent_runs=2,
    )
    proj = ProjectService(db_conn, test_settings).register_project(
        name="Worker Test Project", repo_path="$CODE_ROOT/p1"
    )

    blocking_adapter = _BlockingTestAdapter(block_seconds=0.3)
    worker = RunWorker(
        test_settings,
        adapter_factory=lambda name, run_id: blocking_adapter,
    )

    run_svc = RunService(db_conn, settings=test_settings)
    # Queue 4 read-only runs
    run_ids = []
    for i in range(4):
        r = run_svc.create_run(
            project_id=proj.id,
            workflow_type=WorkflowType.ASK,
            execution_mode=ExecutionMode.READ_ONLY,
            prompt_text=f"Question {i}",
            start_immediately=False,
        )
        assert r.status == RunStatus.QUEUED
        run_ids.append(r.id)

    worker.start()
    try:
        # Wait for all runs to finish
        deadline = time.time() + 5.0
        while time.time() < deadline:
            completed_count = 0
            for rid in run_ids:
                if run_svc.get_run(rid).status == RunStatus.COMPLETED:
                    completed_count += 1
            if completed_count == 4:
                break
            time.sleep(0.05)

        assert completed_count == 4
        # Concurrency semaphore must have capped simultaneous runs at 2
        assert blocking_adapter.max_observed_active <= 2
    finally:
        worker.stop()


def test_workspace_write_exclusivity_under_worker(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    test_settings = Settings(
        data_dir=settings.data_dir,
        db_path=settings.db_path,
        worktrees_dir=settings.worktrees_dir,
        code_root=settings.code_root,
        vault_root=settings.vault_root,
        max_concurrent_runs=4,
    )
    proj = ProjectService(db_conn, test_settings).register_project(
        name="Write Exclusivity Project", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, test_settings)

    wi = wi_svc.create_work_item(project_id=proj.id, title="Item Write 1")
    wi = wt_svc.ensure_worktree(wi.id)
    assert wi.worktree_path is not None

    blocking_adapter = _BlockingTestAdapter(block_seconds=0.2)
    worker = RunWorker(
        test_settings,
        adapter_factory=lambda name, run_id: blocking_adapter,
    )

    run_svc = RunService(db_conn, settings=test_settings)
    # Queue 2 WORKSPACE_WRITE runs targeting the SAME work item / directory
    r1 = run_svc.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        working_directory=wi.worktree_path,
        prompt_text="Write step 1",
        start_immediately=False,
    )
    r2 = run_svc.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        working_directory=wi.worktree_path,
        prompt_text="Write step 2",
        start_immediately=False,
    )

    worker.start()
    try:
        deadline = time.time() + 5.0
        while time.time() < deadline:
            st1 = run_svc.get_run(r1.id).status
            st2 = run_svc.get_run(r2.id).status
            if st1 == RunStatus.COMPLETED and st2 == RunStatus.COMPLETED:
                break
            time.sleep(0.05)

        assert run_svc.get_run(r1.id).status == RunStatus.COMPLETED
        assert run_svc.get_run(r2.id).status == RunStatus.COMPLETED
        # Must have run serially due to write exclusivity
        assert blocking_adapter.max_observed_active == 1
    finally:
        worker.stop()


def test_queued_run_cancellation(
    db_conn: sqlite3.Connection,
    settings: Settings,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Cancel Test", repo_path="$CODE_ROOT/p_cancel"
    )
    run_svc = RunService(db_conn, settings=settings)
    queued_run = run_svc.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.ASK,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Never executed",
        start_immediately=False,
    )
    assert queued_run.status == RunStatus.QUEUED

    worker = RunWorker(settings)
    cancelled = worker.cancel_run(queued_run.id)
    assert cancelled.status == RunStatus.CANCELLED

    # Verify run remains cancelled and cannot be started
    with pytest.raises(Exception):
        run_svc.start_run(queued_run.id)


def test_startup_recovery_unlocks_stale_running_runs(
    db_conn: sqlite3.Connection,
    settings: Settings,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Stale Recovery", repo_path="$CODE_ROOT/stale"
    )
    run_svc = RunService(db_conn, settings=settings)

    # Inject a stale RUNNING run as if from a crashed server process
    stale_run = run_svc.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.ASK,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Stale prompt",
        start_immediately=True,
    )
    assert stale_run.status == RunStatus.RUNNING

    # Worker start triggers startup recovery
    worker = RunWorker(settings)
    worker.start()
    try:
        updated = run_svc.get_run(stale_run.id)
        assert updated.status == RunStatus.FAILED
        assert "Interrupted by server restart" in (updated.error_message or "")

        traces = run_svc.list_traces(stale_run.id)
        trace_types = [t.event_type for t in traces]
        assert TraceEventType.GUARDRAIL in trace_types
        assert TraceEventType.ERROR in trace_types
    finally:
        worker.stop()
