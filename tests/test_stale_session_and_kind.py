"""Stale session cookie after a server restart, and work item kind values posted by templates."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import WorkItemKind
from app.security import SESSION_COOKIE_NAME

TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "ui" / "templates"
KIND_SELECT = re.compile(r'<select name="kind"[^>]*>(.*?)</select>', re.S)
OPTION_VALUE = re.compile(r'<option value="([^"]*)"')


def test_template_kind_options_are_valid_work_item_kinds() -> None:
    valid = {k.value for k in WorkItemKind}
    found = []
    for path in TEMPLATES.rglob("*.html"):
        for block in KIND_SELECT.findall(path.read_text(encoding="utf-8")):
            found.extend((path.name, v) for v in OPTION_VALUE.findall(block))
    assert found, "expected at least one kind select in templates"
    bad = [(name, v) for name, v in found if v not in valid]
    assert not bad, f"templates post invalid work item kinds: {bad}"


def _client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")


def test_uppercase_kind_is_accepted(settings: Settings) -> None:
    client = _client(settings)
    client.get("/")
    origin = {"Origin": f"http://127.0.0.1:{settings.port}", "Accept": "application/json"}
    repo = settings.code_root / "kindrepo" if settings.code_root else None
    resp = client.post(
        "/projects",
        json={"name": "KindRepo", "repo_path": str(repo), "preferred_adapter": "noop", "focus": True},
        headers=origin,
    )
    assert resp.status_code == 201, resp.text
    pid = resp.json()["id"]
    wi = client.post(
        "/work-items",
        json={"project_id": pid, "title": "Upper kind", "kind": "FEATURE", "pre_plan": False},
        headers=origin,
    )
    assert wi.status_code in (200, 201), wi.text
    assert wi.json()["kind"] == "feature"


def test_stale_cookie_form_post_redirects_with_fresh_cookie(settings: Settings) -> None:
    client = _client(settings)
    client.get("/")
    client.cookies.set(SESSION_COOKIE_NAME, "stale-from-previous-server-run")
    resp = client.post(
        "/projects",
        data={"name": "x", "repo_path": "x"},
        headers={"Origin": f"http://127.0.0.1:{settings.port}", "Accept": "text/html"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/?tk=error&toast=")
    assert SESSION_COOKIE_NAME in resp.headers.get("set-cookie", "")


def test_stale_cookie_json_post_still_forbidden(settings: Settings) -> None:
    client = _client(settings)
    client.get("/")
    client.cookies.set(SESSION_COOKIE_NAME, "stale")
    resp = client.post(
        "/projects",
        json={"name": "x", "repo_path": "x"},
        headers={"Origin": f"http://127.0.0.1:{settings.port}", "Accept": "application/json"},
    )
    assert resp.status_code == 403


def test_stale_cookie_cross_origin_still_forbidden(settings: Settings) -> None:
    client = _client(settings)
    client.cookies.set(SESSION_COOKIE_NAME, "stale")
    resp = client.post(
        "/projects",
        data={"name": "x", "repo_path": "x"},
        headers={"Origin": "http://evil.example", "Accept": "text/html"},
        follow_redirects=False,
    )
    assert resp.status_code == 403
