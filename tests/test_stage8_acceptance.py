"""Stage 8 end-to-end Milestone M1 acceptance test suite."""

from __future__ import annotations

from pathlib import Path
import subprocess

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from scripts.check_quality import run_all_checks


def test_static_safety_and_architecture_invariants() -> None:
    violations = run_all_checks()
    assert violations == []


def test_end_to_end_m1_user_loop_via_localhost_ui(
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    # Snapshot initial vault file hashes to prove 100% read-only vault preservation
    before_vault_files = {
        p.relative_to(temp_obsidian_vault).as_posix(): p.read_bytes()
        for p in temp_obsidian_vault.rglob("*")
        if p.is_file()
    }

    app = create_app(settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")

    # 1. Bootstrap session cookie from localhost dashboard
    home = client.get("/")
    assert home.status_code == 200
    headers = {
        "Origin": f"http://127.0.0.1:{settings.port}",
        "Accept": "application/json",
    }

    # 2. Register project using portable $CODE_ROOT and Obsidian folder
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
    proj_id = reg.json()["id"]

    # 3. View deterministic project briefing (JSON + dashboard HTML)
    brief_resp = client.get("/briefing")
    assert brief_resp.status_code == 200
    brief_data = brief_resp.json()
    assert brief_data["git"]["available"] is True
    assert brief_data["git"]["branch"] == "main"
    note_titles = [n["title"] for n in brief_data["obsidian"]["notes"]]
    assert "Alpha Overview" in note_titles

    dash_html = client.get("/").text
    assert "Projects/Alpha/Overview.md" in dash_html

    # 4. Create coding work item and allocate isolated Git worktree
    wi_resp = client.post(
        "/work-items",
        json={
            "project_id": proj_id,
            "title": "Build context packer",
            "kind": "feature",
        },
        headers=headers,
    )
    assert wi_resp.status_code == 201
    wi_id = wi_resp.json()["id"]

    wt_resp = client.post(f"/work-items/{wi_id}/worktree", headers=headers)
    assert wt_resp.status_code == 200
    wt_data = wt_resp.json()
    assert wt_data["branch_name"] == f"wi/{wi_id}-build-context-packer"
    wt_dir = Path(wt_data["worktree_path"])
    assert wt_dir.exists()

    # Primary checkout must remain untouched on 'main'
    primary_branch = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=str(temp_git_repo),
        shell=False,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert primary_branch == "main"

    # 5. Transition lifecycle through human review to DONE (rejecting agent DONE)
    # Changed: moving to review now requires something to review, so leave an uncommitted change.
    (wt_dir / "feature.txt").write_text("work in progress", encoding="utf-8")
    for next_st in ("READY", "IN_PROGRESS", "READY_FOR_REVIEW"):
        tr = client.post(
            f"/work-items/{wi_id}/transition",
            json={"to_status": next_st, "actor": "agent" if next_st != "READY" else "human"},
            headers=headers,
        )
        assert tr.status_code == 200

    # Agent cannot mark DONE
    agent_done = client.post(
        f"/work-items/{wi_id}/transition",
        json={"to_status": "DONE", "actor": "agent"},
        headers=headers,
    )
    assert agent_done.status_code == 409

    # Human confirms DONE
    human_done = client.post(
        f"/work-items/{wi_id}/transition",
        json={"to_status": "DONE", "actor": "human"},
        headers=headers,
    )
    assert human_done.status_code == 200
    assert human_done.json()["status"] == "DONE"

    # Event log contains created + worktree_assigned + 4 status transitions = 6 events
    events = client.get(f"/work-items/{wi_id}/events").json()
    assert len(events) == 6

    # 6. Verify Obsidian vault was never modified on disk
    after_vault_files = {
        p.relative_to(temp_obsidian_vault).as_posix(): p.read_bytes()
        for p in temp_obsidian_vault.rglob("*")
        if p.is_file()
    }
    assert after_vault_files == before_vault_files
