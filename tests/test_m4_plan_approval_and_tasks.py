"""Stage 1 tests: Milestone M4 propose_plan validation and approved plan-to-task conversion."""

from __future__ import annotations

import sqlite3

import pytest

from app.config import Settings
from app.models import ApprovalStatus, ProposalType, TaskStatus
from app.services import ConflictError, ValidationError
from app.services.approvals import ApprovalService
from app.services.projects import ProjectService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService


def test_propose_plan_payload_validation(
    db_conn: sqlite3.Connection,
    settings: Settings,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha Plan", repo_path="$CODE_ROOT/alpha-plan"
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="Feature with Plan"
    )
    approvals = ApprovalService(db_conn)

    # Missing / empty title -> ValidationError
    with pytest.raises(ValidationError, match="non-empty 'title'"):
        approvals.propose(
            project_id=proj.id,
            work_item_id=wi.id,
            proposal_type=ProposalType.PROPOSE_PLAN,
            payload={"title": "   ", "steps": [{"title": "Step 1"}]},
        )

    # Missing steps / tasks -> ValidationError
    with pytest.raises(ValidationError, match="non-empty list of steps"):
        approvals.propose(
            project_id=proj.id,
            work_item_id=wi.id,
            proposal_type=ProposalType.PROPOSE_PLAN,
            payload={"title": "Empty Plan", "steps": []},
        )

    # Step missing title -> ValidationError
    with pytest.raises(ValidationError, match="requires a non-empty title"):
        approvals.propose(
            project_id=proj.id,
            work_item_id=wi.id,
            proposal_type=ProposalType.PROPOSE_PLAN,
            payload={
                "title": "Bad Step Plan",
                "steps": [{"title": "Step 1"}, {"title": "   "}],
            },
        )

    # Valid plan with dict steps
    ap1 = approvals.propose(
        project_id=proj.id,
        work_item_id=wi.id,
        proposal_type=ProposalType.PROPOSE_PLAN,
        payload={
            "title": "Refactor Plan",
            "steps": [
                {"title": "Step 1: Extract service", "description": "Separate files"},
                {"title": "Step 2: Add tests", "description": "Cover all branches"},
            ],
        },
    )
    assert ap1.id is not None
    assert ap1.status == ApprovalStatus.PENDING

    # Valid plan with string steps normalized to dicts
    ap2 = approvals.propose(
        project_id=proj.id,
        work_item_id=wi.id,
        proposal_type=ProposalType.PROPOSE_PLAN,
        payload={
            "title": "Quick Plan",
            "tasks": ["Do this", "Do that"],
        },
    )
    assert ap2.id is not None
    assert ap2.status == ApprovalStatus.PENDING


def test_approve_plan_atomically_creates_ordered_tasks(
    db_conn: sqlite3.Connection,
    settings: Settings,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha Exec", repo_path="$CODE_ROOT/alpha-exec"
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="Work Item 1"
    )
    approvals = ApprovalService(db_conn)
    tasks_svc = TaskService(db_conn)

    ap = approvals.propose(
        project_id=proj.id,
        work_item_id=wi.id,
        proposal_type=ProposalType.PROPOSE_PLAN,
        payload={
            "title": "Migration Plan",
            "description": "Step by step migration",
            "steps": [
                {"title": "Step 1: Update schema", "description": "Add columns"},
                {"title": "Step 2: Migrate data", "description": "Run script"},
                {"title": "Step 3: Verify data", "description": "Check counts"},
            ],
        },
    )

    approved = approvals.approve(ap.id, reviewer_note="Looks good, proceed")
    assert approved.status == ApprovalStatus.APPROVED
    assert approved.executed_at is not None

    # Verify tasks created in creation order
    tasks = sorted(tasks_svc.list_tasks(proj.id), key=lambda t: t.id)
    assert len(tasks) == 3
    assert [t.title for t in tasks] == [
        "Step 1: Update schema",
        "Step 2: Migrate data",
        "Step 3: Verify data",
    ]
    for t in tasks:
        assert t.work_item_id == wi.id
        assert t.source_approval_id == ap.id
        assert t.status == TaskStatus.OPEN

    # Idempotency check: duplicate approve call raises ConflictError and creates NO additional tasks
    with pytest.raises(ConflictError, match="cannot be executed twice"):
        approvals.approve(ap.id)

    tasks_after = tasks_svc.list_tasks(proj.id)
    assert len(tasks_after) == 3


def test_reject_plan_does_not_create_tasks(
    db_conn: sqlite3.Connection,
    settings: Settings,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha Reject", repo_path="$CODE_ROOT/alpha-reject"
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="Rejected Feature"
    )
    approvals = ApprovalService(db_conn)
    tasks_svc = TaskService(db_conn)

    ap = approvals.propose(
        project_id=proj.id,
        work_item_id=wi.id,
        proposal_type=ProposalType.PROPOSE_PLAN,
        payload={
            "title": "Bad Plan",
            "steps": [{"title": "Risky step"}],
        },
    )

    rejected = approvals.reject(ap.id, reviewer_note="Too risky")
    assert rejected.status == ApprovalStatus.REJECTED

    tasks = tasks_svc.list_tasks(proj.id)
    assert len(tasks) == 0

    with pytest.raises(ConflictError, match="cannot be decided again"):
        approvals.reject(ap.id)
