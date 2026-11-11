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
    with pytest.raises( sqlite3.IntegrityError, match="append-only"):
        db_conn.execute(
            "UPDATE work_item_events SET to_status = 'DONE' WHERE id = ?",
            (events[1].id,),
        )


def test_flexible_multi_hop_transition_and_markdown_plan_extraction(
    db_conn: sqlite3.Connection, settings: Settings
) -> None:
    from app.agents.hermes import _extract_markdown_plan_steps, parse_hermes_output
    from app.models import ProposalType

    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha"
    )
    svc = WorkItemService(db_conn)
    item = svc.create_work_item(project_id=proj.id, title="Flexible jump test")

    # Jump directly from BACKLOG -> IN_PROGRESS via transition_status_flexible
    updated = svc.transition_status_flexible(
        item.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN, reason="Quick start"
    )
    assert updated.status == WorkItemStatus.IN_PROGRESS

    # Jump directly from IN_PROGRESS -> DONE via transition_status_flexible
    done_item = svc.transition_status_flexible(
        item.id, WorkItemStatus.DONE, actor=ActorType.HUMAN, reason="Quick finish"
    )
    assert done_item.status == WorkItemStatus.DONE

    # Agents are still blocked from marking DONE even via transition_status_flexible
    item2 = svc.create_work_item(project_id=proj.id, title="Agent blocked test")
    with pytest.raises(InvalidTransitionError):
        svc.transition_status_flexible(
            item2.id, WorkItemStatus.DONE, actor=ActorType.AGENT
        )

    # Verify Markdown plan fallback extraction when local LLM outputs numbered Markdown steps
    raw_md = (
        "# GitDigest CLI Implementation Plan\n\n"
        "1. **Create CLI parser**: Build argparse CLI in gitdigest.py\n"
        "2. **Add Git log collector**: Run git log with subprocess\n"
        "3. **Write unit tests**: Add pytest suite in tests/test_gitdigest.py\n"
    )
    title, steps = _extract_markdown_plan_steps(raw_md)
    assert title == "GitDigest CLI Implementation Plan"
    assert len(steps) == 3
    assert steps[0]["title"] == "Create CLI parser"

    parsed = parse_hermes_output(raw_md, workflow_type="plan")
    assert len(parsed.proposals) == 1
    assert parsed.proposals[0].proposal_type == ProposalType.PROPOSE_PLAN
    assert len(parsed.proposals[0].payload["steps"]) == 3
