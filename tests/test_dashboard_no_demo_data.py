"""Cockpit partials must render real data or honest empty states, never demo placeholders."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

FORBIDDEN = ("Alex", "#38", "Demo", "split-bill", "split_bill", "wt/7", "Good morning")


def _client(settings: Settings) -> tuple[TestClient, dict[str, str]]:
    client = TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")
    assert client.get("/").status_code == 200
    headers = {"Origin": f"http://127.0.0.1:{settings.port}", "Accept": "application/json"}
    return client, headers


def _assert_clean(html: str) -> None:
    for word in FORBIDDEN:
        assert word not in html, word


def test_empty_dashboard_has_no_demo_data(settings: Settings) -> None:
    client, _ = _client(settings)
    html = client.get("/").text
    _assert_clean(html)
    assert "No pending approvals" in html
    assert "No runs yet" in html


def test_dashboard_shows_real_project_data(
    settings: Settings, temp_git_repo: Path, temp_obsidian_vault: Path
) -> None:
    client, headers = _client(settings)
    reg = client.post(
        "/projects",
        json={
            "name": "Alpha Companion",
            "alias": "alpha",
            "repo_path": "$CODE_ROOT/alpha-app",
            "obsidian_path": "Projects/Alpha",
            "default_branch": "main",
            "focus": True,
        },
        headers=headers,
    )
    assert reg.status_code == 201
    pid = reg.json()["id"]
    wi = client.post(
        "/work-items",
        json={"project_id": pid, "title": "Build context packer", "kind": "feature"},
        headers=headers,
    )
    assert wi.status_code == 201
    wi_id = wi.json()["id"]

    html = client.get("/").text
    _assert_clean(html)
    assert "Build context packer" in html
    assert "Projects/Alpha/Overview.md" in html
    assert "Alpha Overview" in html
    assert 'data-handoff-work-item-id="%d"' % wi_id in html
    assert 'data-archive-work-item-id=""' in html
    assert 'data-proposal-type="' not in html  # no approvals yet
    assert "No pending approvals" in html


def test_dashboard_inspector_streams_active_run(settings: Settings, temp_git_repo: Path) -> None:
    client, headers = _client(settings)
    reg = client.post(
        "/projects",
        json={
            "name": "Alpha Companion",
            "alias": "alpha",
            "repo_path": "$CODE_ROOT/alpha-app",
            "default_branch": "main",
            "focus": True,
        },
        headers=headers,
    )
    pid = reg.json()["id"]
    from app.db import connect_db

    conn = connect_db(settings.db_path)
    conn.execute(
        """INSERT INTO runs (project_id, workflow_type, execution_mode, status, adapter_name, model_name,
           working_directory, prompt_text, summary_text, created_at)
           VALUES (?, 'plan', 'READ_ONLY', 'RUNNING', 'noop', 'm', '.', 'p', '', '2026-01-01T00:00:00Z')""",
        (pid,),
    )
    conn.close()
    html = client.get("/").text
    _assert_clean(html)
    assert 'data-stream-run-id="' in html
    assert "LIVE" in html


MEMORY_PLACEHOLDERS = (
    "Starter Packs",
    "Cross-Project Vault Search",
    "8,000 tokens",
    "Token Budget Allocation",
    "Local operator",
    "Hello,",
    "Secrets Redacted",
    "Path Jail Verified",
    "Last synced",
)


def test_memory_tab_renders_only_real_vault_data(
    settings: Settings, temp_git_repo: Path, temp_obsidian_vault: Path
) -> None:
    client, headers = _client(settings)
    reg = client.post(
        "/projects",
        json={
            "name": "Alpha Companion",
            "alias": "alpha",
            "repo_path": "$CODE_ROOT/alpha-app",
            "obsidian_path": "Projects/Alpha",
            "default_branch": "main",
            "focus": True,
        },
        headers=headers,
    )
    assert reg.status_code == 201
    html = client.get("/").text
    start = html.index('id="cockpit-view-memory"')
    memory = html[start : html.index("</section>", html.index("memory-grid-episodes"))]
    inspector = html[html.index('id="inspector-memory"') :]
    assert "Alpha Overview" in memory
    assert "Projects/Alpha/Overview.md" in memory
    assert "Handoff 2026-10-24" in memory
    assert "Local companion test project." in inspector
    for word in MEMORY_PLACEHOLDERS:
        assert word not in html, word


def test_memory_tab_empty_state_without_vault_notes(settings: Settings) -> None:
    client, _ = _client(settings)
    html = client.get("/").text
    assert "0 notes in briefing" in html
    for word in MEMORY_PLACEHOLDERS:
        assert word not in html, word
