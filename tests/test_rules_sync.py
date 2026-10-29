"""Unit and integration tests for bidirectional Obsidian -> In-Repo Rules Auto-Sync."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.db import connect_db, init_db
from app.main import create_app
from app.models import NoteType
from app.services import SecurityViolationError
from app.services.projects import ProjectService
from app.services.rules_sync import RulesSyncService


def test_rules_sync_preview_and_atomic_apply(
    tmp_path: Path, settings: Settings, temp_obsidian_vault: Path, temp_git_repo: Path
) -> None:
    db_file = tmp_path / "test.db"
    conn = connect_db(db_file)
    init_db(conn)

    proj_svc = ProjectService(conn, settings)
    project = proj_svc.register_project(
        name="Sync Alpha",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Alpha",
        focus=True,
    )

    # 1. Create approved decisions file in Obsidian vault
    decisions_file = temp_obsidian_vault / "Projects" / "Alpha" / "Decisions.md"
    decisions_file.parent.mkdir(parents=True, exist_ok=True)
    decisions_file.write_text(
        """## 1. Local-First Storage Architecture
- **Status:** Approved
- **Decision:** Use SQLite3 with WAL mode for local metadata persistence.
- **Consequences:** Zero external database server requirements.

## 2. Coding Agent Sandbox Policy
- **Status:** Approved
- **Decision:** Subprocess execution must strictly enforce shell=False with fixed argument arrays.
""",
        encoding="utf-8",
    )

    sync_svc = RulesSyncService(conn, settings)

    # 2. Preview sync without mutating repo
    preview = sync_svc.preview_sync(project.id)
    assert preview["project_id"] == project.id
    assert preview["has_changes"] is True
    file_map = {f["rel_path"]: f for f in preview["files"]}
    assert "docs/DECISIONS.md" in file_map
    assert ".cursorrules" in file_map
    assert "AGENTS.md" in file_map

    assert "Local-First Storage Architecture" in file_map["docs/DECISIONS.md"]["diff"]
    assert "Coding Agent Sandbox Policy" in file_map[".cursorrules"]["diff"]

    # Files must not exist yet on repo disk before apply
    assert not (temp_git_repo / "docs" / "DECISIONS.md").exists()
    assert not (temp_git_repo / ".cursorrules").exists()

    # 3. Apply sync atomically
    res = sync_svc.apply_sync(project.id)
    assert res["count"] == 3
    assert set(res["synced_files"]) == {"docs/DECISIONS.md", ".cursorrules", "AGENTS.md"}

    # Verify files created on disk with correct content
    dec_text = (temp_git_repo / "docs" / "DECISIONS.md").read_text(encoding="utf-8")
    assert "# Architectural Decisions Log — Sync Alpha" in dec_text
    assert "Use SQLite3 with WAL mode" in dec_text

    cursor_text = (temp_git_repo / ".cursorrules").read_text(encoding="utf-8")
    assert "Coding Rules for IDE Agents (.cursorrules)" in cursor_text
    assert "Safe Subprocess: Always use shell=False" in cursor_text

    agents_text = (temp_git_repo / "AGENTS.md").read_text(encoding="utf-8")
    assert "<!-- START_TESSELLA_RULES -->" in agents_text
    assert "<!-- END_TESSELLA_RULES -->" in agents_text
    assert "Coding Rules for IDE Agents" in agents_text

    # 4. Idempotency: second preview after apply should have has_changes == False
    second_preview = sync_svc.preview_sync(project.id)
    # The diffs should be empty because files on disk match target content
    assert second_preview["has_changes"] is False
    for f in second_preview["files"]:
        assert f["has_changes"] is False
        assert f["diff"] == ""


def test_rules_sync_security_path_jailing(
    tmp_path: Path, settings: Settings, temp_obsidian_vault: Path, temp_git_repo: Path
) -> None:
    db_file = tmp_path / "test.db"
    conn = connect_db(db_file)
    init_db(conn)

    proj_svc = ProjectService(conn, settings)
    project = proj_svc.register_project(
        name="Path Escape Proj",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Alpha",
    )

    sync_svc = RulesSyncService(conn, settings)

    # Monkeypatch target file list to include an escape attempt
    orig_preview = sync_svc.preview_sync

    def malicious_preview(project_id: int):
        data = orig_preview(project_id)
        data["files"].append({
            "rel_path": "../../evil.txt",
            "has_changes": True,
            "diff": "+evil",
            "target_content": "evil content",
            "exists_on_disk": False,
        })
        return data

    sync_svc.preview_sync = malicious_preview  # type: ignore[method-assign]

    with pytest.raises(SecurityViolationError, match="Path escape attempt"):
        sync_svc.apply_sync(project.id)


def test_rules_sync_api_endpoints(
    settings: Settings, temp_git_repo: Path, temp_obsidian_vault: Path
) -> None:
    app = create_app(settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")
    client.get("/")
    headers = {
        "Origin": f"http://127.0.0.1:{settings.port}",
        "Accept": "application/json",
    }

    # Register project
    p_resp = client.post(
        "/projects",
        json={"name": "API Sync Proj", "repo_path": "$CODE_ROOT/alpha-app", "obsidian_path": "Projects/Alpha", "focus": True},
        headers=headers,
    )
    proj_id = p_resp.json()["id"]

    # Create Decisions.md
    dec_file = temp_obsidian_vault / "Projects" / "Alpha" / "Decisions.md"
    dec_file.parent.mkdir(parents=True, exist_ok=True)
    dec_file.write_text("## 1. Local-First Engine\n- **Decision:** Pure Python and SQLite.\n", encoding="utf-8")

    # 1. GET /projects/{id}/rules-sync/preview
    prev_resp = client.get(f"/projects/{proj_id}/rules-sync/preview", headers=headers)
    assert prev_resp.status_code == 200
    prev_data = prev_resp.json()
    assert prev_data["project_name"] == "API Sync Proj"
    assert prev_data["has_changes"] is True

    # 2. POST /projects/{id}/rules-sync (JSON)
    apply_resp = client.post(f"/projects/{proj_id}/rules-sync", headers=headers)
    assert apply_resp.status_code == 200
    res_data = apply_resp.json()
    assert "docs/DECISIONS.md" in res_data["synced_files"]
    assert (temp_git_repo / "docs" / "DECISIONS.md").exists()

    # 3. POST /projects/{id}/rules-sync (HTMX returns approvals partial)
    htmx_headers = {
        "Origin": f"http://127.0.0.1:{settings.port}",
        "HX-Request": "true",
    }
    htmx_resp = client.post(f"/projects/{proj_id}/rules-sync", headers=htmx_headers)
    assert htmx_resp.status_code == 200
    assert "Approval Queue" in htmx_resp.text
