"""Stage 4 tests: FastAPI + Jinja2/HTMX localhost UI and Host/Origin/cookie protection."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.security import SESSION_COOKIE_NAME


def _make_client(settings: Settings) -> TestClient:
    app = create_app(settings)
    return TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")


def test_session_cookie_attributes_and_localhost_host_guard(settings: Settings) -> None:
    client = _make_client(settings)

    # Disallowed Host header is rejected even on GET
    bad_host = client.get("/", headers={"Host": "evil.example:8780"})
    assert bad_host.status_code == 403

    bad_port = client.get("/", headers={"Host": "127.0.0.1:9999"})
    assert bad_port.status_code == 403

    # Valid localhost GET sets HttpOnly + SameSite=strict session cookie
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Tessella" in resp.text
    set_cookie = resp.headers.get("set-cookie", "")
    assert SESSION_COOKIE_NAME in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "samesite=strict" in set_cookie.lower()


def test_post_rejects_missing_or_cross_origin_and_missing_cookie(
    settings: Settings,
) -> None:
    client = _make_client(settings)
    # Bootstrap valid session cookie
    get_resp = client.get("/")
    assert get_resp.status_code == 200

    payload = {"name": "Alpha", "repo_path": "$CODE_ROOT/alpha"}

    # Missing Origin -> 403
    no_origin = client.post(
        "/projects",
        json=payload,
        headers={"Accept": "application/json"},
    )
    assert no_origin.status_code == 403

    # Cross-origin Origin -> 403
    evil_origin = client.post(
        "/projects",
        json=payload,
        headers={
            "Origin": "http://evil.example",
            "Accept": "application/json",
        },
    )
    assert evil_origin.status_code == 403

    # Wrong port Origin -> 403
    wrong_port_origin = client.post(
        "/projects",
        json=payload,
        headers={
            "Origin": "http://127.0.0.1:3000",
            "Accept": "application/json",
        },
    )
    assert wrong_port_origin.status_code == 403

    # Fresh client WITHOUT session cookie -> 403 even with valid Origin + Host
    unauthenticated = _make_client(settings)
    no_cookie = unauthenticated.post(
        "/projects",
        json=payload,
        headers={
            "Origin": f"http://127.0.0.1:{settings.port}",
            "Accept": "application/json",
        },
    )
    assert no_cookie.status_code == 403


def test_ui_htmx_and_json_workflows_projects_items_approvals_runs(
    settings: Settings,
) -> None:
    client = _make_client(settings)
    client.get("/")
    origin_headers = {"Origin": f"http://127.0.0.1:{settings.port}"}
    htmx_headers = {**origin_headers, "HX-Request": "true"}

    # Register two projects via HTMX form and focus switch
    r_p1 = client.post(
        "/projects",
        data={"name": "Alpha", "alias": "a", "repo_path": "$CODE_ROOT/alpha"},
        headers=htmx_headers,
    )
    assert r_p1.status_code == 200
    assert "Alpha" in r_p1.text

    r_p2 = client.post(
        "/projects",
        json={"name": "Beta", "alias": "b", "repo_path": "$CODE_ROOT/beta"},
        headers={**origin_headers, "Accept": "application/json"},
    )
    assert r_p2.status_code == 201
    p2_id = r_p2.json()["id"]

    # Switch focus to Beta
    r_focus = client.post(
        f"/projects/{p2_id}/focus",
        headers={**origin_headers, "Accept": "application/json"},
    )
    assert r_focus.status_code == 200
    assert r_focus.json()["is_focused"] is True

    # Create work item via HTMX partial
    r_wi = client.post(
        "/work-items",
        data={"title": "Implement UI", "kind": "feature"},
        headers=htmx_headers,
    )
    assert r_wi.status_code == 200
    assert "Implement UI" in r_wi.text

    items = client.get("/work-items").json()
    assert len(items) == 1
    wi_id = items[0]["id"]

    # Invalid transition returns 409 Conflict
    bad_tr = client.post(
        f"/work-items/{wi_id}/transition",
        json={"to_status": "DONE"},
        headers={**origin_headers, "Accept": "application/json"},
    )
    assert bad_tr.status_code == 409

    # Valid transition BACKLOG -> READY
    ok_tr = client.post(
        f"/work-items/{wi_id}/transition",
        json={"to_status": "READY"},
        headers={**origin_headers, "Accept": "application/json"},
    )
    assert ok_tr.status_code == 200
    assert ok_tr.json()["status"] == "READY"

    events = client.get(f"/work-items/{wi_id}/events").json()
    assert len(events) == 2

    # Submit proposal & approve atomically; duplicate approve returns 409
    prop = client.post(
        "/approvals",
        json={"proposal_type": "create_task", "payload": {"title": "Verify Origin"}},
        headers=origin_headers,
    )
    assert prop.status_code == 201
    ap_id = prop.json()["id"]

    ap_ok = client.post(
        f"/approvals/{ap_id}/approve",
        headers=htmx_headers,
    )
    assert ap_ok.status_code == 200
    assert "APPROVED" in ap_ok.text

    ap_dup = client.post(
        f"/approvals/{ap_id}/approve",
        headers={**origin_headers, "Accept": "application/json"},
    )
    assert ap_dup.status_code == 409

    # Trigger deterministic noop run and inspect traces
    run_resp = client.post(
        "/runs",
        json={"workflow_type": "ask", "execution_mode": "READ_ONLY", "prompt_text": "Ping"},
        headers={**origin_headers, "Accept": "application/json"},
    )
    assert run_resp.status_code == 201
    run_id = run_resp.json()["id"]
    traces = client.get(f"/runs/{run_id}/traces").json()
    assert len(traces) >= 2
