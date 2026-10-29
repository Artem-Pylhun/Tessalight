"""Tests for client feature intake, pre-planning workflow, status dropdown, and UI overhaul."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.main import create_app
from app.models import WorkflowType, WorkItemStatus


@pytest.fixture
def test_env(settings: Settings, temp_git_repo: Path):
    app = create_app(settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")

    # Bootstrap session cookie from localhost dashboard
    home = client.get("/")
    assert home.status_code == 200

    headers = {
        "Origin": f"http://127.0.0.1:{settings.port}",
    }

    # Register test project
    reg = client.post(
        "/projects",
        json={
            "name": "Alpha Companion",
            "repo_path": str(temp_git_repo),
            "default_branch": "main",
            "preferred_adapter": "noop",
            "focus": True,
        },
        headers={**headers, "Accept": "application/json"},
    )
    assert reg.status_code == 201
    proj_data = reg.json()

    return {
        "client": client,
        "project": proj_data,
        "headers": headers,
        "settings": settings,
    }


def test_client_feature_intake_to_backlog(test_env):
    """User submits client feature brief with long spec without pre-plan flag."""
    client = test_env["client"]
    proj = test_env["project"]
    headers = test_env["headers"]

    long_spec = (
        "Client Requirement: As a paying user, I need an automated monthly PDF invoice generator.\n"
        "Acceptance Criteria:\n"
        "- Must generate PDF using headless browser or reportlab\n"
        "- Zero external cloud calls\n"
        "- Must include VAT calculation"
    )

    resp = client.post(
        "/work-items",
        data={
            "project_id": str(proj["id"]),
            "title": "Monthly PDF Invoicing Engine",
            "kind": "feature",
            "description": long_spec,
            "pre_plan": "0",
        },
        headers={**headers, "HX-Request": "true"},
    )
    assert resp.status_code == 200
    html = resp.text

    assert "Monthly PDF Invoicing Engine" in html
    assert "Client Specification &amp; Requirements" in html
    assert "VAT calculation" in html
    # Status should be Backlog
    assert 'class="status-pill status-pill-backlog"' in html


def test_client_feature_intake_with_pre_planning(test_env):
    """User submits client feature with pre_plan=1; should auto-transition to PLANNING and launch read-only PLAN run."""
    client = test_env["client"]
    proj = test_env["project"]
    headers = test_env["headers"]

    spec = "Client wants Stripe webhook retry logic with exponential backoff."

    resp = client.post(
        "/work-items",
        data={
            "project_id": str(proj["id"]),
            "title": "Stripe Webhook Idempotency",
            "kind": "feature",
            "description": spec,
            "pre_plan": "1",
        },
        headers={**headers, "HX-Request": "true"},
    )
    assert resp.status_code == 200
    html = resp.text

    assert "Stripe Webhook Idempotency" in html
    # Should be in Planning status
    assert 'class="status-pill status-pill-planning"' in html

    # Verify run list via API
    runs_resp = client.get(f"/runs?project_id={proj['id']}", headers={"Accept": "application/json"})
    assert runs_resp.status_code == 200
    runs = runs_resp.json()
    assert any(r["workflow_type"] == "plan" and r["execution_mode"] == "READ_ONLY" for r in runs)


def test_ticket_status_dropdown_transition(test_env):
    """User transitions status via the single status dropdown selector."""
    client = test_env["client"]
    proj = test_env["project"]
    headers = test_env["headers"]

    create_resp = client.post(
        "/work-items",
        data={
            "project_id": str(proj["id"]),
            "title": "Test Status Dropdown",
            "description": "Testing status change",
            "kind": "feature",
        },
        headers={**headers, "Accept": "application/json"},
    )
    assert create_resp.status_code == 201
    wi_id = create_resp.json()["id"]

    # Select PLANNING from dropdown
    resp = client.post(
        f"/work-items/{wi_id}/transition",
        data={"to_status": "PLANNING"},
        headers={**headers, "HX-Request": "true"},
    )
    assert resp.status_code == 200
    html = resp.text

    assert 'class="status-pill status-pill-planning"' in html


def test_ui_overhaul_elements_present(test_env):
    """Verify presence of search filter strip, prompt chips, command palette script, and no multi-button cluster."""
    client = test_env["client"]
    proj = test_env["project"]
    headers = test_env["headers"]

    client.post(
        "/work-items",
        data={
            "project_id": str(proj["id"]),
            "title": "Sample Item for UI Verification",
            "description": "Testing UI elements",
            "kind": "feature",
        },
        headers={**headers, "Accept": "application/json"},
    )

    resp = client.get("/work-items", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    html = resp.text

    # Search filter strip
    assert "wi-filter-strip" in html
    assert "wi-filter-btn" in html
    assert 'data-filter="BACKLOG"' in html
    assert 'data-filter="IN_PROGRESS"' in html

    # Client intake details drawer
    assert "client-intake-details" in html
    assert "spec-textarea" in html
    assert "⚡ Create &amp; Pre-Plan Architecture" in html

    # Status pill dropdown
    assert "status-pill" in html
    assert "status-dropdown" in html

    # Prompt chips
    assert "prompt-chips-row" in html
    assert "🧪 Add Tests" in html
    assert "🧹 Refactor" in html

    # No cluttered "&rarr; STATE" buttons in actions
    assert 'btn-ghost-border">&rarr;' not in html

    # Command palette script in base page
    base_resp = client.get("/")
    assert base_resp.status_code == 200
    assert "/static/command-palette.js" in base_resp.text
    assert "Ctrl K" in base_resp.text
