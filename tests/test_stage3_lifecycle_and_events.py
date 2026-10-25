"""Stage 3 tests: work-item lifecycle state machine, human-only DONE gate, and append-only events."""

from __future__ import annotations

import sqlite3

import pytest

from app.config import Settings
from app.models import ActorType, WorkItemEventType, WorkItemStatus
from app.services import InvalidTransitionError
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService


def test_full_valid_lifecycle_and_ordered_append_only_events(
    db_conn: sqlite3.Connection, settings: Settings
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha"
    )
    svc = WorkItemService(db_conn)
    item = svc.create_work_item(project_id=proj.id, title="Implement state machine")
    assert item.status == WorkItemStatus.BACKLOG

    steps = [
        (WorkItemStatus.PLANNING, ActorType.AGENT),
        (WorkItemStatus.READY, ActorType.HUMAN),
        (WorkItemStatus.IN_PROGRESS, ActorType.AGENT),
        (WorkItemStatus.BLOCKED_ON_USER, ActorType.AGENT),
        (WorkItemStatus.IN_PROGRESS, ActorType.HUMAN),
        (WorkItemStatus.READY_FOR_REVIEW, ActorType.AGENT),
        (WorkItemStatus.DONE, ActorType.HUMAN),
    ]
    for target, actor in steps:
        item = svc.transition_status(item.id, target, actor=actor, reason=f"to {target}")
        assert item.status == target

    events = svc.list_events(item.id)
    assert len(events) == 1 + len(steps)
    assert events[0].event_type == WorkItemEventType.CREATED
    assert events[0].to_status == WorkItemStatus.BACKLOG
    assert [e.to_status for e in events[1:]] == [s[0] for s in steps]


def test_invalid_transitions_and_non_human_done_rejected(
    db_conn: sqlite3.Connection, settings: Settings
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha"
    )
    svc = WorkItemService(db_conn)
    item = svc.create_work_item(project_id=proj.id, title="Guard DONE transition")

    # Cannot jump directly from BACKLOG to IN_PROGRESS or DONE
    with pytest.raises(InvalidTransitionError):
        svc.transition_status(item.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)
    with pytest.raises(InvalidTransitionError):
        svc.transition_status(item.id, WorkItemStatus.DONE, actor=ActorType.HUMAN)

    # Advance to READY_FOR_REVIEW
    svc.transition_status(item.id, WorkItemStatus.READY, actor=ActorType.HUMAN)
    svc.transition_status(item.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)
    svc.transition_status(item.id, WorkItemStatus.READY_FOR_REVIEW, actor=ActorType.AGENT)

    # Agent or system CANNOT mark DONE
    assert WorkItemStatus.DONE not in svc.allowed_transitions_for(
        WorkItemStatus.READY_FOR_REVIEW, actor=ActorType.AGENT
    )
    with pytest.raises(InvalidTransitionError, match="only a human"):
        svc.transition_status(item.id, WorkItemStatus.DONE, actor=ActorType.AGENT)
    with pytest.raises(InvalidTransitionError, match="only a human"):
        svc.transition_status(item.id, WorkItemStatus.DONE, actor=ActorType.SYSTEM)

    # Failed transitions must NOT append bogus events or alter status
    assert svc.get_work_item(item.id).status == WorkItemStatus.READY_FOR_REVIEW
    assert len(svc.list_events(item.id)) == 4  # created + READY + IN_PROGRESS + READY_FOR_REVIEW

    # Human can mark DONE, and DONE is terminal
    svc.transition_status(item.id, WorkItemStatus.DONE, actor=ActorType.HUMAN)
    with pytest.raises(InvalidTransitionError):
        svc.transition_status(item.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)
    with pytest.raises(InvalidTransitionError):
        svc.transition_status(item.id, WorkItemStatus.ABANDONED, actor=ActorType.HUMAN)


def test_abandoned_terminal_state_and_immutable_event_log(
    db_conn: sqlite3.Connection, settings: Settings
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha"
    )
    svc = WorkItemService(db_conn)
    item = svc.create_work_item(project_id=proj.id, title="Spike abandoned idea")
    svc.transition_status(item.id, WorkItemStatus.ABANDONED, actor=ActorType.HUMAN)

    # ABANDONED is terminal
    with pytest.raises(InvalidTransitionError):
        svc.transition_status(item.id, WorkItemStatus.BACKLOG, actor=ActorType.HUMAN)

    # Attempting to mutate or delete event history fails via SQLite triggers
    events = svc.list_events(item.id)
    assert len(events) == 2
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db_conn.execute("DELETE FROM work_item_events WHERE id = ?", (events[0].id,))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db_conn.execute(
            "UPDATE work_item_events SET to_status = 'DONE' WHERE id = ?",
            (events[1].id,),
        )
