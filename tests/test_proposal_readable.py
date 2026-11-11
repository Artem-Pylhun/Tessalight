"""Pending plan approvals render as readable steps, not raw JSON."""

from __future__ import annotations

import html
import sqlite3

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import ProposalType
from app.services.approvals import ApprovalService
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService


def test_plan_approval_renders_steps_for_humans(db_conn: sqlite3.Connection, settings: Settings) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Readable", repo_path="$CODE_ROOT/readable", focus=True
    )
    wi = WorkItemService(db_conn).create_work_item(project_id=proj.id, title="Add done command")
    ApprovalService(db_conn).propose(
        project_id=proj.id,
        work_item_id=wi.id,
        proposal_type=ProposalType.PROPOSE_PLAN,
        payload={
            "title": "Add 'done' command",
            "steps": [
                {"title": "Modify Command Parser", "description": "Recognise the done command."},
                {"title": "Write Unit Tests", "description": "Cover marking an item done."},
            ],
        },
    )
    db_conn.commit()

    client = TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")
    page = html.unescape(client.get("/").text)

    assert 'class="pr-readable"' in page
    assert "Plan proposal" in page
    assert "<strong>Modify Command Parser</strong>" in page
    assert "<span>Recognise the done command.</span>" in page
    # Raw JSON is still available, but only inside a collapsed <details>.
    assert "Raw proposal (JSON)" in page
    raw_start = page.index('"steps"')
    assert page.rfind("<details", 0, raw_start) > page.rfind("</details>", 0, raw_start)


def test_inline_card_approval_shows_plan_steps(db_conn: sqlite3.Connection, settings: Settings) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Inline", repo_path="$CODE_ROOT/inline", focus=True
    )
    wi = WorkItemService(db_conn).create_work_item(project_id=proj.id, title="Append command")
    ApprovalService(db_conn).propose(
        project_id=proj.id,
        work_item_id=wi.id,
        proposal_type=ProposalType.PROPOSE_PLAN,
        payload={"title": "Append plan", "steps": [{"title": "Add append()", "description": "In todo.py"}]},
    )
    db_conn.commit()
    client = TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")
    page = html.unescape(client.get("/").text)
    start = page.index(f'id="wi-card-{wi.id}"')
    card = page[start : page.index("</article>", start)]
    block = card[card.index('class="wf-approval"') :]
    assert "Show the plan" in block
    assert "<strong>Add append()</strong>" in block
