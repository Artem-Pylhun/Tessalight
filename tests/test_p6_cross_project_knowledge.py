"""Tests for Phase P6: Cross-Project Obsidian Knowledge Reuse via SQLite FTS5."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from app.config import Settings
from app.models import ApprovalStatus, NoteType
from app.services.approvals import ApprovalService
from app.services.context_packer import ContextPacker
from app.services.knowledge_reuse import KnowledgeReuseService
from app.services.notes import NoteService
from app.services.projects import ProjectService


def test_p6_cross_project_knowledge_search_and_starter_seeding(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    """Verify decisions & episodes from Project Alpha can be retrieved and proposed to seed Project Beta."""
    proj_svc = ProjectService(db_conn, settings)
    proj_alpha = proj_svc.register_project(
        name="Alpha Service",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Alpha",
    )

    beta_repo = temp_git_repo.parent / "beta-service"
    beta_repo.mkdir(parents=True, exist_ok=True)
    proj_beta = proj_svc.register_project(
        name="Beta Service",
        repo_path=str(beta_repo),
        obsidian_path="Projects/Beta",
    )

    note_svc = NoteService(db_conn)
    note_svc.create_note(
        project_id=proj_alpha.id,
        title="Idempotent Approval Gate Pattern",
        note_type=NoteType.DECISION,
        obsidian_rel_path="Projects/Alpha/Decisions.md",
        content="Use atomic SQLite transitions (WHERE status = 'PENDING') and SHA-256 precondition checks before writing to Obsidian.",
    )
    note_svc.create_note(
        project_id=proj_alpha.id,
        title="Episode: Subprocess Sandbox Hardening",
        note_type=NoteType.FINDING,
        obsidian_rel_path="Projects/Alpha/Episodes/sandbox-episode.md",
        content="Always run git and CLI adapters with shell=False and scrub cloud secrets from child environments.",
    )

    reuse_svc = KnowledgeReuseService(db_conn, settings)

    # 1. Cross-project search from Beta finds Alpha's notes while excluding Beta's own notes
    hits = reuse_svc.search_cross_project_knowledge(
        "SQLite approval SHA-256 shell=False",
        exclude_project_id=proj_beta.id,
    )
    assert len(hits) >= 2
    assert all(h["source_project_id"] == proj_alpha.id for h in hits)
    assert any("Idempotent Approval Gate Pattern" in h["title"] for h in hits)

    # 2. Propose starter knowledge note for Project Beta
    proposal = reuse_svc.propose_project_starter_knowledge(
        proj_beta.id,
        query="SQLite approval shell=False",
    )
    assert proposal.project_id == proj_beta.id
    assert proposal.status == ApprovalStatus.PENDING

    payload = json.loads(proposal.payload_json)
    assert payload["rel_path"] == "Projects/Beta/Inherited-Patterns.md"
    assert "Alpha Service" in payload["content"]
    assert "Idempotent Approval Gate Pattern" in payload["content"]

    # 3. Human approves the starter knowledge proposal -> written to Obsidian vault & indexed in Beta's notes_fts
    approvals_svc = ApprovalService(db_conn, vault_root=settings.vault_root)
    approved = approvals_svc.approve(proposal.id)
    assert approved.status == ApprovalStatus.APPROVED

    written_file = settings.vault_root / "Projects" / "Beta" / "Inherited-Patterns.md"
    assert written_file.exists()
    assert "Idempotent Approval Gate Pattern" in written_file.read_text(encoding="utf-8")

    # 4. ContextPacker for Project Beta now retrieves the inherited knowledge via FTS5
    beta_pack = ContextPacker(db_conn, settings).build_context_pack(
        proj_beta.id,
        query_text="Idempotent Approval Gate",
    )
    beta_retrieved_titles = [n["title"] for n in beta_pack["retrieved_notes"]]
    assert "Inherited Patterns — Beta Service" in beta_retrieved_titles
