"""Declarative workflow graph with human-in-the-loop gate inspection and parallel READ_ONLY fan-out."""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
import sqlite3
from typing import Any

from app.agents.base import CodingAgentAdapter
from app.config import Settings
from app.db import connect_db
from app.models import (
    ApprovalStatus,
    ExecutionMode,
    ProposalType,
    Run,
    TaskStatus,
    WorkItemStatus,
    WorkflowType,
)
from app.services import ValidationError
from app.services.approvals import ApprovalService
from app.services.runs import RunService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService


class WorkflowNode(StrEnum):
    INTAKE = "INTAKE"
    PLAN = "PLAN"
    HUMAN_APPROVAL_GATE = "HUMAN_APPROVAL_GATE"
    IMPLEMENT_VERIFY_LOOP = "IMPLEMENT_VERIFY_LOOP"
    AUTOMATED_REVIEW = "AUTOMATED_REVIEW"
    HUMAN_MERGE_GATE = "HUMAN_MERGE_GATE"
    DONE_EPISODE = "DONE_EPISODE"


@dataclass(frozen=True)
class WorkflowNodeSpec:
    node: WorkflowNode
    label: str
    is_human_gate: bool
    next_nodes: tuple[WorkflowNode, ...]


WORKFLOW_GRAPH: dict[WorkflowNode, WorkflowNodeSpec] = {
    WorkflowNode.INTAKE: WorkflowNodeSpec(
        node=WorkflowNode.INTAKE,
        label="Work Item Intake",
        is_human_gate=False,
        next_nodes=(WorkflowNode.PLAN,),
    ),
    WorkflowNode.PLAN: WorkflowNodeSpec(
        node=WorkflowNode.PLAN,
        label="Architecture & Plan Generation (READ_ONLY)",
        is_human_gate=False,
        next_nodes=(WorkflowNode.HUMAN_APPROVAL_GATE,),
    ),
    WorkflowNode.HUMAN_APPROVAL_GATE: WorkflowNodeSpec(
        node=WorkflowNode.HUMAN_APPROVAL_GATE,
        label="Human Plan Approval Gate",
        is_human_gate=True,
        next_nodes=(WorkflowNode.IMPLEMENT_VERIFY_LOOP, WorkflowNode.PLAN),
    ),
    WorkflowNode.IMPLEMENT_VERIFY_LOOP: WorkflowNodeSpec(
        node=WorkflowNode.IMPLEMENT_VERIFY_LOOP,
        label="Step Controller Implement & Verify Loop (WORKSPACE_WRITE)",
        is_human_gate=False,
        next_nodes=(WorkflowNode.AUTOMATED_REVIEW, WorkflowNode.PLAN),
    ),
    WorkflowNode.AUTOMATED_REVIEW: WorkflowNodeSpec(
        node=WorkflowNode.AUTOMATED_REVIEW,
        label="Automated Diff & Security Review (READ_ONLY)",
        is_human_gate=False,
        next_nodes=(WorkflowNode.HUMAN_MERGE_GATE, WorkflowNode.IMPLEMENT_VERIFY_LOOP),
    ),
    WorkflowNode.HUMAN_MERGE_GATE: WorkflowNodeSpec(
        node=WorkflowNode.HUMAN_MERGE_GATE,
        label="Human Merge & Completion Gate",
        is_human_gate=True,
        next_nodes=(WorkflowNode.DONE_EPISODE, WorkflowNode.IMPLEMENT_VERIFY_LOOP),
    ),
    WorkflowNode.DONE_EPISODE: WorkflowNodeSpec(
        node=WorkflowNode.DONE_EPISODE,
        label="Done & Episodic Memory Preservation",
        is_human_gate=False,
        next_nodes=(),
    ),
}


MAX_RESEARCH_FANOUT = 3
_RESEARCH_ANGLES = (
    "Focus on the existing code and architecture relevant to this question.",
    "Focus on risks, edge cases and security implications.",
    "Focus on tests, documentation and prior decisions related to this question.",
)


class WorkflowGraphService:
    """Inspect declarative workflow state and execute parallel READ_ONLY research fan-out."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings

    def inspect_workflow_state(self, work_item_id: int) -> dict[str, Any]:
        wi = WorkItemService(self._conn).get_work_item(work_item_id)
        approvals = ApprovalService(self._conn, vault_root=self._settings.vault_root).list_approvals(
            wi.project_id
        )
        wi_plans = [
            a for a in approvals
            if a.work_item_id == wi.id and a.proposal_type == ProposalType.PROPOSE_PLAN
        ]
        pending_plans = [a for a in wi_plans if a.status == ApprovalStatus.PENDING]
        approved_plans = [a for a in wi_plans if a.status == ApprovalStatus.APPROVED]

        tasks = TaskService(self._conn).list_tasks(wi.project_id, work_item_id=wi.id)
        all_tasks_done = bool(tasks) and all(t.status in (TaskStatus.DONE, TaskStatus.CANCELLED) for t in tasks)

        review_runs = self._conn.execute(
            "SELECT id FROM runs WHERE work_item_id = ? AND workflow_type = 'review' AND status = 'COMPLETED'",
            (wi.id,),
        ).fetchall()

        if wi.status == WorkItemStatus.DONE:
            current_node = WorkflowNode.DONE_EPISODE
        elif wi.status == WorkItemStatus.READY_FOR_REVIEW or (all_tasks_done and review_runs):
            current_node = WorkflowNode.HUMAN_MERGE_GATE
        elif all_tasks_done and not review_runs:
            current_node = WorkflowNode.AUTOMATED_REVIEW
        elif pending_plans or wi.status == WorkItemStatus.BLOCKED_ON_USER:
            current_node = WorkflowNode.HUMAN_APPROVAL_GATE
        elif approved_plans or tasks or wi.status == WorkItemStatus.IN_PROGRESS:
            current_node = WorkflowNode.IMPLEMENT_VERIFY_LOOP
        elif wi.status == WorkItemStatus.PLANNING:
            current_node = WorkflowNode.PLAN
        else:
            current_node = WorkflowNode.INTAKE

        spec = WORKFLOW_GRAPH[current_node]
        order = list(WORKFLOW_GRAPH)
        return {
            "work_item_id": wi.id,
            "work_item_status": str(wi.status),
            "current_node": str(current_node),
            "label": spec.label,
            "is_human_gate": spec.is_human_gate,
            "next_nodes": [str(n) for n in spec.next_nodes],
            "pending_plan_approvals": len(pending_plans),
            "total_tasks": len(tasks),
            "completed_tasks": sum(1 for t in tasks if t.status == TaskStatus.DONE),
            "nodes": [
                {
                    "id": str(k),
                    "label": v.label,
                    "is_human_gate": v.is_human_gate,
                    "active": k == current_node,
                    "state": (
                        "active" if k == current_node
                        else "done" if order.index(k) < order.index(current_node)
                        else "upcoming"
                    ),
                    "gate_status": (
                        ("waiting for human" if k == current_node else "passed" if order.index(k) < order.index(current_node) else "closed")
                        if v.is_human_gate else ""
                    ),
                }
                for k, v in WORKFLOW_GRAPH.items()
            ],
        }

    def enqueue_research_fanout(
        self,
        project_id: int,
        question: str,
        *,
        n: int = MAX_RESEARCH_FANOUT,
        adapter_name: str = "noop",
        work_item_id: int | None = None,
        working_directory: str = "",
    ) -> list[Run]:
        """Create up to MAX_RESEARCH_FANOUT QUEUED READ_ONLY research runs; the worker bounds concurrency."""
        clean = question.strip()
        if not clean:
            raise ValidationError("Research question must not be empty.")
        count = max(1, min(int(n), MAX_RESEARCH_FANOUT))
        run_svc = RunService(self._conn, settings=self._settings)
        return [
            run_svc.create_run(
                project_id=project_id,
                work_item_id=work_item_id,
                workflow_type=WorkflowType.RESEARCH,
                execution_mode=ExecutionMode.READ_ONLY,
                adapter_name=adapter_name,
                working_directory=working_directory,
                prompt_text=(
                    f"Research question: {clean}"
                    + chr(10) * 2
                    + f"Angle {i + 1}/{count}: {_RESEARCH_ANGLES[i]}"
                ),
                start_immediately=False,
            )
            for i in range(count)
        ]

    def run_parallel_research(
        self,
        project_id: int,
        prompts: Sequence[str],
        adapter: CodingAgentAdapter,
        *,
        work_item_id: int | None = None,
        working_directory: str = "",
        max_workers: int = 4,
    ) -> list[Run]:
        """Fan-out multiple strictly READ_ONLY research runs in parallel and gather their completed results."""
        clean_prompts = [p.strip() for p in prompts if p and p.strip()]
        if not clean_prompts:
            return []

        run_svc = RunService(self._conn, settings=self._settings)
        created_runs: list[Run] = []
        for p in clean_prompts:
            r = run_svc.create_run(
                project_id=project_id,
                work_item_id=work_item_id,
                workflow_type=WorkflowType.RESEARCH,
                execution_mode=ExecutionMode.READ_ONLY,
                adapter_name=adapter.name,
                working_directory=working_directory,
                prompt_text=p,
                start_immediately=True,
            )
            created_runs.append(r)

        db_path = self._settings.db_path
        use_threads = db_path is not None and str(db_path) != ":memory:" and Path(db_path).exists()

        if not use_threads:
            return [run_svc.execute_with_adapter(r.id, adapter) for r in created_runs]

        def _exec_one(run_id: int) -> Run:
            worker_conn = connect_db(db_path)
            try:
                worker_svc = RunService(worker_conn, settings=self._settings)
                return worker_svc.execute_with_adapter(run_id, adapter)
            finally:
                worker_conn.close()

        with ThreadPoolExecutor(max_workers=min(max_workers, len(created_runs))) as pool:
            futures = [pool.submit(_exec_one, r.id) for r in created_runs]
            return [f.result() for f in futures]
