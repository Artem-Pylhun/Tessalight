"""Stage 10 tests: Multi-PC portability ($CODE_ROOT/$VAULT_ROOT), manifest sync, and doctor diagnostics."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sqlite3
import subprocess

import pytest

from app.cli import main as cli_main
from app.config import Settings
from app.db import connect_db, init_db
from app.models import ApprovalStatus, WorkItemKind
from app.services.approvals import ApprovalService
from app.services.briefing import BriefingService
from app.services.context_packer import ContextPacker
from app.services.handoffs import HandoffService
from app.services.manifest import ManifestService
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(path), shell=False, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@tessella.local"], cwd=str(path), shell=False, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Dev Test"], cwd=str(path), shell=False, check=True, capture_output=True)
    (path / "README.md").write_text("# Project Root\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(path), shell=False, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=str(path), shell=False, check=True, capture_output=True)


def test_end_to_end_multi_pc_simulation_sync_and_restoration(tmp_path: Path) -> None:
    # -------------------------------------------------------------
    # 1. Simulate Machine A (Laptop)
    # -------------------------------------------------------------
    pc_a = tmp_path / "machine_a"
    code_a = pc_a / "code"
    vault_a = pc_a / "vault"
    data_a = pc_a / "data"
    for d in (code_a, vault_a, data_a):
        d.mkdir(parents=True, exist_ok=True)

    settings_a = Settings(
        data_dir=data_a,
        db_path=data_a / "tessella.db",
        worktrees_dir=data_a / "worktrees",
        code_root=code_a,
        vault_root=vault_a,
    )
    init_db(settings_a.db_path)
    conn_a = connect_db(settings_a.db_path)

    # Initialize Git repository and Obsidian vault on Machine A
    repo_a = code_a / "core-service"
    _init_git_repo(repo_a)

    proj_obs_a = vault_a / "Projects" / "CoreService"
    proj_obs_a.mkdir(parents=True, exist_ok=True)
    (proj_obs_a / "Overview.md").write_text("# CoreService Overview\nArchitecture notes.\n", encoding="utf-8")

    # Register project on Machine A using portable roots
    proj_svc_a = ProjectService(conn_a, settings_a)
    proj_a = proj_svc_a.register_project(
        name="CoreService",
        alias="core",
        repo_path="$CODE_ROOT/core-service",
        obsidian_path="Projects/CoreService",
        default_branch="main",
        focus=True,
    )

    # Create work item and worktree on Machine A
    wi_svc_a = WorkItemService(conn_a)
    wi_a = wi_svc_a.create_work_item(project_id=proj_a.id, title="Implement cache layer", kind=WorkItemKind.FEATURE)
    wt_svc_a = WorktreeService(conn_a, settings_a)
    wi_a = wt_svc_a.ensure_worktree(wi_a.id)
    wt_path_a = Path(wi_a.worktree_path)

    (wt_path_a / "cache.py").write_text("class Cache: pass\n", encoding="utf-8")
    subprocess.run(["git", "add", "cache.py"], cwd=str(wt_path_a), shell=False, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Add cache scaffold"], cwd=str(wt_path_a), shell=False, check=True, capture_output=True)

    # Generate handoff on Machine A
    handoff_svc_a = HandoffService(conn_a, settings_a)
    result_a = handoff_svc_a.create_handoff(
        project_id=proj_a.id,
        work_item_id=wi_a.id,
        blockers=["Waiting on Redis cluster"],
        next_steps=["Benchmark latency", "Write integration tests"],
        custom_notes="Finished caching scaffold on Machine A.",
    )

    # Approve handoff proposal on Machine A -> writes atomically to Obsidian vault
    approval_svc_a = ApprovalService(conn_a, vault_root=settings_a.vault_root)
    approval_svc_a.approve(result_a.handoff_approval.id, reviewer_note="Approved on Laptop")
    conn_a.close()

    # Export portable manifest from Machine A
    conn_a = connect_db(settings_a.db_path)
    manifest = ManifestService(conn_a, settings_a).export_manifest()
    conn_a.close()

    manifest_file = tmp_path / "tessella_manifest.json"
    manifest_file.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # -------------------------------------------------------------
    # 2. Simulate Sync to Machine B (Workstation with DIFFERENT paths!)
    # -------------------------------------------------------------
    pc_b = tmp_path / "machine_b"
    code_b = pc_b / "different_code_path"
    vault_b = pc_b / "different_vault_path"
    data_b = pc_b / "different_data_path"
    for d in (code_b, vault_b, data_b):
        d.mkdir(parents=True, exist_ok=True)

    # Sync Git repo: clone/copy from repo_a to code_b
    repo_b = code_b / "core-service"
    shutil.copytree(repo_a, repo_b)

    # Sync Obsidian vault: copy vault_a to vault_b
    shutil.copytree(vault_a, vault_b, dirs_exist_ok=True)

    # -------------------------------------------------------------
    # 3. Bootstrap & Restore Context on Machine B
    # -------------------------------------------------------------
    settings_b = Settings(
        data_dir=data_b,
        db_path=data_b / "tessella.db",
        worktrees_dir=data_b / "worktrees",
        code_root=code_b,
        vault_root=vault_b,
    )
    init_db(settings_b.db_path)
    conn_b = connect_db(settings_b.db_path)

    # Import project manifest on Machine B
    manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
    imported = ManifestService(conn_b, settings_b).import_manifest(manifest_data)
    assert len(imported) == 1
    proj_b = imported[0]
    assert proj_b.name == "CoreService"
    assert proj_b.repo_path == "$CODE_ROOT/core-service"

    # ContextPacker and BriefingService on Machine B automatically restore full context!
    packer_b = ContextPacker(conn_b, settings_b)
    pack_b = packer_b.pack_context(proj_b.id)

    # Verify Git state resolved on Machine B
    assert pack_b["git_status"]["available"] is True
    assert pack_b["git_status"]["branch"] == "main"
    assert pack_b["git_status"]["repo_path"] == str(repo_b.resolve())

    # Verify Obsidian briefing & latest handoff restored on Machine B
    latest_handoff = packer_b.get_latest_handoff(proj_b.id)
    assert latest_handoff is not None
    assert latest_handoff.category == "handoff"
    assert "Projects/CoreService/Handoffs/" in latest_handoff.rel_path

    briefing_svc_b = BriefingService(conn_b, settings_b)
    brief_b = briefing_svc_b.build_briefing(proj_b.id)
    assert brief_b.git.available is True
    note_paths = [n.rel_path for n in brief_b.obsidian.notes]
    assert latest_handoff.rel_path in note_paths

    conn_b.close()


def test_manifest_export_and_import_cli(
    settings: Settings,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    init_db(settings.db_path)
    conn = connect_db(settings.db_path)
    ProjectService(conn, settings).register_project(
        name="Omega",
        repo_path="$CODE_ROOT/omega",
        obsidian_path="Projects/Omega",
        focus=True,
    )
    conn.close()

    export_out = tmp_path / "exported.json"
    code_exp = cli_main(["project", "export", "-o", str(export_out)], settings=settings)
    assert code_exp == 0
    assert export_out.exists()

    # Read exported JSON
    data = json.loads(export_out.read_text(encoding="utf-8"))
    assert data["version"] == "1.0"
    assert len(data["projects"]) == 1
    assert data["projects"][0]["name"] == "Omega"

    # Import into a separate second settings database
    db_2 = tmp_path / "pc2.db"
    settings_2 = Settings(
        data_dir=tmp_path / "pc2_data",
        db_path=db_2,
        worktrees_dir=tmp_path / "pc2_wt",
        code_root=tmp_path / "pc2_code",
        vault_root=tmp_path / "pc2_vault",
    )
    init_db(db_2)

    code_imp = cli_main(["project", "import", str(export_out), "--overwrite"], settings=settings_2)
    assert code_imp == 0
    captured = capsys.readouterr().out
    assert "Imported 1 projects" in captured


def test_doctor_diagnostics_for_machine_specific_paths_and_broken_worktrees(
    settings: Settings,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    init_db(settings.db_path)
    conn = connect_db(settings.db_path)

    # 1. Project with machine-specific hardcoded path and non-existent directories
    hardcoded_abs = "C:/Users/OldUser/SecretProject" if Path("C:/").exists() else "/home/olduser/secret_project"
    proj_svc = ProjectService(conn, settings)
    proj = proj_svc.register_project(
        name="Legacy",
        repo_path=hardcoded_abs,
        obsidian_path="NonExistent/Folder",
    )

    # 2. Work item referencing a non-existent worktree path
    wi_svc = WorkItemService(conn)
    wi = wi_svc.create_work_item(project_id=proj.id, title="Broken worktree item")
    conn.execute(
        "UPDATE work_items SET branch_name = ?, worktree_path = ? WHERE id = ?",
        ("wi/1-broken", str(tmp_path / "missing_worktree_dir"), wi.id),
    )
    conn.commit()
    conn.close()

    # Run doctor
    cli_main(["doctor"], settings=settings)
    output = capsys.readouterr().out

    assert "[WARN] Project 'Legacy' uses machine-specific path" in output
    assert "for multi-PC portability" in output
    assert "has missing worktree directory" in output


def test_briefing_and_worktree_resilience_on_missing_directory(
    settings: Settings,
    tmp_path: Path,
) -> None:
    init_db(settings.db_path)
    conn = connect_db(settings.db_path)

    # Register project with repo path that doesn't exist on disk
    proj = ProjectService(conn, settings).register_project(
        name="Ghost",
        repo_path="$CODE_ROOT/non_existent_folder",
        obsidian_path="Projects/Ghost",
    )

    # BriefingService must NOT crash; it should return a clean snapshot with available=False
    briefing = BriefingService(conn, settings).build_briefing(proj.id)
    assert briefing.git.available is False
    assert "Cannot resolve" in (briefing.git.error or "") or "does not exist" in (briefing.git.error or "")

    conn.close()
