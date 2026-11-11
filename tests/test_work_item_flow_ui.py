"""Work-item flow: sidebar badge, per-status next action, inline approvals, safe return_to."""

from __future__ import annotations

import re
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.api.deps import safe_return_to
from app.config import Settings
from app.main import create_app
from app.services.approvals import ApprovalService
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService


def _client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")


def _post(client: TestClient, url: str, data: dict[str, str]):
    return client.post(
        url,
        data=data,
        headers={"Origin": f"http://127.0.0.1:{client.base_url.port}"},
        follow_redirects=False,
    )


def _setup(conn: sqlite3.Connection, settings: Settings, statuses: list[str]) -> list[int]:
    proj = ProjectService(conn, settings).register_project(
        name="Flow", repo_path="$CODE_ROOT/alpha-app", preferred_adapter="noop"
    )
    ids = []
    for i, st in enumerate(statuses):
        wi = WorkItemService(conn).create_work_item(project_id=proj.id, title=f"Item {i}")
        conn.execute("UPDATE work_items SET status = ? WHERE id = ?", (st, wi.id))
        ids.append(wi.id)
    conn.commit()
    return ids


def _card(html: str, wi_id: int) -> str:
    start = html.index(f'id="wi-card-{wi_id}"')
    end = html.index("</article>", start)
    return html[start:end]


def _badge(html: str) -> str | None:
    m = re.search(r'id="workstation-open-badge"[^>]*>(\d+)<', html)
    return m.group(1) if m else None


def test_badge_counts_only_open_items(db_conn, settings) -> None:
    _setup(db_conn, settings, ["BACKLOG", "IN_PROGRESS", "DONE", "ABANDONED"])
    html = _client(settings).get("/").text
    assert _badge(html) == "2"


def test_badge_hidden_when_nothing_open(db_conn, settings) -> None:
    _setup(db_conn, settings, ["DONE", "ABANDONED"])
    html = _client(settings).get("/").text
    assert _badge(html) is None


@pytest.mark.parametrize(
    ("status", "needle", "forbidden"),
    [
        ("BACKLOG", 'data-action="plan"', 'data-action="implement"'),
        ("PLANNING", "Planning run in progress", 'data-action="implement"'),
        ("READY", 'data-action="implement"', 'data-action="plan"'),
        ("IN_PROGRESS", 'data-action="to-review"', 'data-action="confirm-merge"'),
        ("BLOCKED_ON_USER", "needs you", 'data-action="confirm-merge"'),
        ("READY_FOR_REVIEW", 'data-action="confirm-merge"', 'data-action="to-review"'),
        ("DONE", "Done.", 'data-action="confirm-merge"'),
        ("ABANDONED", "Abandoned.", 'data-action="plan"'),
    ],
)
def test_card_shows_next_action_per_status(db_conn, settings, status, needle, forbidden) -> None:
    (wid,) = _setup(db_conn, settings, [status])
    card = _card(_client(settings).get("/").text, wid)
    assert needle in card
    assert forbidden not in card
    assert 'class="wf-stepper' in card
    if status == "IN_PROGRESS":
        assert 'data-action="run-tests"' in card
    if status == "READY_FOR_REVIEW":
        assert 'data-action="open-diff"' in card


def test_pending_approval_inline_on_card(db_conn, settings) -> None:
    (wid,) = _setup(db_conn, settings, ["PLANNING"])
    proj = ProjectService(db_conn, settings).get_focused_project()
    ap = ApprovalService(db_conn, max_payload_bytes=settings.trace_payload_max_bytes, vault_root=settings.vault_root).propose(
        project_id=proj.id,
        proposal_type="propose_plan",
        payload={"title": "My Plan", "steps": [{"title": "a"}, {"title": "b"}]},
        work_item_id=wid,
    )
    card = _card(_client(settings).get("/").text, wid)
    assert f"/approvals/{ap.id}/approve" in card
    assert f"/approvals/{ap.id}/reject" in card
    assert "My Plan" in card
    assert "Planning run in progress" not in card


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("/?view=workstation&wi=3", True),
        ("/", True),
        ("//evil.com", False),
        ("http://x", False),
        ("https://evil.com/", False),
        ("evil.com", False),
        ("", False),
        (None, False),
        ("/" + chr(92) + "evil.com", False),
        ("/ok\r\nSet-Cookie: x=1", False),
    ],
)
def test_safe_return_to(value, ok) -> None:
    assert (safe_return_to(value) == value) is ok
    if not ok:
        assert safe_return_to(value) == "/"


def test_transition_honors_safe_return_to_with_toast(db_conn, settings) -> None:
    (wid,) = _setup(db_conn, settings, ["IN_PROGRESS"])
    client = _client(settings)
    client.get("/")
    resp = _post(
        client,
        f"/work-items/{wid}/transition",
        {
            "to_status": "READY_FOR_REVIEW",
            "actor": "human",
            "flexible": "true",
            "return_to": f"/?view=workstation&wi={wid}",
            "toast": f"#{wid} -> Review",
        },
    )
    assert resp.status_code == 303
    loc = resp.headers["location"]
    assert loc.startswith(f"/?view=workstation&wi={wid}&toast=")
    assert "Review" in loc


@pytest.mark.parametrize("bad", ["//evil.com", "http://x", "evil.com"])
def test_transition_rejects_unsafe_return_to(db_conn, settings, bad) -> None:
    (wid,) = _setup(db_conn, settings, ["IN_PROGRESS"])
    client = _client(settings)
    client.get("/")
    resp = _post(
        client,
        f"/work-items/{wid}/transition",
        {"to_status": "READY_FOR_REVIEW", "actor": "human", "flexible": "true", "return_to": bad, "toast": "x"},
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"


def test_approve_honors_return_to(db_conn, settings) -> None:
    (wid,) = _setup(db_conn, settings, ["PLANNING"])
    proj = ProjectService(db_conn, settings).get_focused_project()
    ap = ApprovalService(db_conn, max_payload_bytes=settings.trace_payload_max_bytes, vault_root=settings.vault_root).propose(
        project_id=proj.id,
        proposal_type="propose_plan",
        payload={"title": "P", "steps": [{"title": "a", "description": "a"}]},
        work_item_id=wid,
    )
    client = _client(settings)
    client.get("/")
    resp = _post(client, f"/approvals/{ap.id}/reject", {"return_to": "/?view=approvals", "toast": "rejected"})
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/?view=approvals&toast=")


def test_review_card_can_go_back_to_in_progress(db_conn, settings) -> None:
    (wid,) = _setup(db_conn, settings, ["READY_FOR_REVIEW"])
    client = _client(settings)
    card = _card(client.get("/").text, wid)
    assert 'data-action="back-to-progress"' in card
    assert 'name="to_status" value="IN_PROGRESS"' in card
    resp = _post(
        client,
        f"/work-items/{wid}/transition",
        {
            "to_status": "IN_PROGRESS",
            "actor": "human",
            "reason": "Sent back from review for more work",
            "return_to": f"/?view=workstation&wi={wid}",
            "toast": f"#{wid} back to In progress",
        },
    )
    assert resp.status_code == 303
    assert WorkItemService(db_conn).get_work_item(wid).status == "IN_PROGRESS"
