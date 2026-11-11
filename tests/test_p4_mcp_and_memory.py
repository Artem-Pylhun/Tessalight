"""Tests for Phase P4: Full MCP (Resources, Prompts, Run Capability Token Auth) & Agent Memory (FTS5, Token Budget, Rolling Summary, Episodic Memory)."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from app.agents.noop import NoopAgentAdapter
from app.config import Settings
from app.mcp.companion_server import create_companion_server
from app.mcp.obsidian_server import create_obsidian_server
from app.models import ActorType, ExecutionMode, NoteType, ProposalType, WorkItemStatus, WorkflowType
from app.services.approvals import ApprovalService
from app.services.context_packer import ContextPacker
from app.services.notes import NoteService
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService


def test_p4_mcp_resources_and_prompts_and_path_jail(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    """Verify MCP resources/list, resources/read (with path jail), prompts/list, and prompts/get."""
    # Populate a note in the vault
    proj_vault = settings.vault_root / "Projects" / "Alpha"
    proj_vault.mkdir(parents=True, exist_ok=True)
    (proj_vault / "Overview.md").write_text("# Alpha Overview\nLocal-first architecture.", encoding="utf-8")

    obs_srv = create_obsidian_server(settings.vault_root)

    # 1. initialize advertises tools, resources, and prompts
    init_resp = obs_srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init_resp is not None
    caps = init_resp["result"]["capabilities"]
    assert "tools" in caps and "resources" in caps and "prompts" in caps

    # 2. resources/list includes static resources and resourceTemplates
    rlist_resp = obs_srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
    assert rlist_resp is not None
    uris = [r["uri"] for r in rlist_resp["result"]["resources"]]
    assert "obsidian://project/overview" in uris
    templates = [t["uriTemplate"] for t in rlist_resp["result"]["resourceTemplates"]]
    assert "obsidian://note/{rel_path}" in templates

    # 3. resources/read valid note via template
    rread_ok = obs_srv.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "resources/read",
            "params": {"uri": "obsidian://note/Projects/Alpha/Overview.md"},
        }
    )
    assert rread_ok is not None
    assert "result" in rread_ok
    assert "Alpha Overview" in rread_ok["result"]["contents"][0]["text"]

    # 4. resources/read blocks path traversal and .obsidian
    for bad_uri in (
        "obsidian://note/../../etc/passwd.md",
        "obsidian://note/.obsidian/app.json",
    ):
        rread_bad = obs_srv.handle_request(
            {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": bad_uri}}
        )
        assert rread_bad is not None
        assert "error" in rread_bad

    # 5. Companion server resources and prompts
    proj = ProjectService(db_conn, settings).register_project(
        name="P4McpProj",
        repo_path="$CODE_ROOT/alpha-app",
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id,
        title="MCP Feature Work Item",
        kind="feature",
    )
    TaskService(db_conn).create_task(
        project_id=proj.id,
        work_item_id=wi.id,
        title="Step 1 for MCP",
    )

    comp_srv = create_companion_server(
        db_conn,
        vault_root=settings.vault_root,
        default_project_id=proj.id,
        default_work_item_id=wi.id,
    )
    wi_res = comp_srv.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "resources/read",
            "params": {"uri": "tessella://work-item/current"},
        }
    )
    assert wi_res is not None
    assert "MCP Feature Work Item" in wi_res["result"]["contents"][0]["text"]

    plist = comp_srv.handle_request({"jsonrpc": "2.0", "id": 6, "method": "prompts/list"})
    assert plist is not None
    prompt_names = {p["name"] for p in plist["result"]["prompts"]}
    assert {"plan_work_item", "implement_task", "fix_failing_tests", "write_handoff"}.issubset(prompt_names)

    pget = comp_srv.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "prompts/get",
            "params": {"name": "plan_work_item", "arguments": {"objective": "Add FTS5 search"}},
        }
    )
    assert pget is not None
    assert "Add FTS5 search" in pget["result"]["messages"][0]["content"]["text"]


def test_p4_mcp_run_token_and_project_binding_enforced(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    """Verify companion-mcp rejects cross-project run_id spoofing and invalid TESSELLA_RUN_TOKEN."""
    proj_a = ProjectService(db_conn, settings).register_project(
        name="ProjA",
        repo_path="$CODE_ROOT/alpha-app",
    )
    other_repo = temp_git_repo.parent / "beta-app"
    other_repo.mkdir(parents=True, exist_ok=True)
    proj_b = ProjectService(db_conn, settings).register_project(
        name="ProjB",
        repo_path=str(other_repo),
    )

    run_svc = RunService(db_conn, settings=settings)
    run_a = run_svc.create_run(
        project_id=proj_a.id,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        adapter_name="noop",
        working_directory=str(temp_git_repo),
        prompt_text="Research A",
        start_immediately=True,
    )
    valid_token = run_svc.issue_run_token(run_a.id)

    # 1. Server with wrong token -> rejected
    srv_bad_tok = create_companion_server(
        db_conn,
        vault_root=settings.vault_root,
        default_project_id=proj_a.id,
        default_run_id=run_a.id,
        run_token="wrong-secret-token",
    )
    resp_bad = srv_bad_tok.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "propose_task", "arguments": {"title": "Unauthorized Task"}},
        }
    )
    assert resp_bad is not None
    assert resp_bad["result"]["isError"] is True
    assert "TESSELLA_RUN_TOKEN" in resp_bad["result"]["content"][0]["text"]

    # 2. Server with valid token but cross-project spoofing -> rejected
    srv_valid = create_companion_server(
        db_conn,
        vault_root=settings.vault_root,
        default_project_id=proj_a.id,
        default_run_id=run_a.id,
        run_token=valid_token,
    )
    resp_cross = srv_valid.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "propose_task",
                "arguments": {"title": "Spoofed Project Task", "project_id": proj_b.id},
            },
        }
    )
    assert resp_cross is not None
    assert resp_cross["result"]["isError"] is True
    assert "belongs to project" in resp_cross["result"]["content"][0]["text"]

    # 3. Valid token and matching project -> succeeds
    resp_ok = srv_valid.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "propose_task", "arguments": {"title": "Authorized Task"}},
        }
    )
    assert resp_ok is not None
    assert resp_ok["result"]["isError"] is False


def test_p4_fts5_retrieval_token_budget_rolling_summary_and_done_episode_proposal(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    """Verify FTS5 note retrieval, token budget accounting, rolling session summary, and DONE episodic memory proposal."""
    proj = ProjectService(db_conn, settings).register_project(
        name="P4MemoryProj",
        repo_path="$CODE_ROOT/alpha-app",
    )
    note_svc = NoteService(db_conn)
    note_svc.create_note(
        project_id=proj.id,
        title="SQLite WAL Concurrency Guide",
        note_type=NoteType.DECISION,
        content="Always use BEGIN IMMEDIATE transactions with WAL mode in SQLite to avoid lock contention.",
    )
    note_svc.create_note(
        project_id=proj.id,
        title="UI Button Palette",
        note_type=NoteType.GENERAL,
        content="Use cockpit slate colors for secondary buttons.",
    )

    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(
        project_id=proj.id,
        title="Fix SQLite WAL lock contention",
        description="Ensure immediate transactions are used.",
        kind="feature",
    )
    wi_svc.transition_status_flexible(wi.id, WorkItemStatus.IN_PROGRESS)

    # Execute 2 runs to populate agent_sessions.rolling_summary
    run_svc = RunService(db_conn, settings=settings)
    for idx in (1, 2):
        r = run_svc.create_run(
            project_id=proj.id,
            work_item_id=wi.id,
            workflow_type=WorkflowType.CONTINUE,
            execution_mode=ExecutionMode.WORKSPACE_WRITE,
            adapter_name="noop",
            prompt_text=f"Turn {idx} on WAL transaction handling",
            start_immediately=True,
        )
        run_svc.execute_with_adapter(r.id, NoopAgentAdapter())

    packer = ContextPacker(db_conn, settings)
    pack = packer.build_context_pack(
        proj.id,
        work_item_id=wi.id,
        max_tokens=1500,
        query_text="SQLite WAL immediate transaction",
    )

    # Verify FTS5 retrieved_notes matched the WAL note
    retrieved_titles = [n["title"] for n in pack["retrieved_notes"]]
    assert "SQLite WAL Concurrency Guide" in retrieved_titles

    # Verify token_budget metadata is recorded in system_framing
    tb = pack["system_framing"]["token_budget"]
    assert tb["max_tokens"] == 1500
    assert tb["estimated_tokens"] > 0

    # Verify rolling session summary was persisted and packed into session_memory
    assert pack["session_memory"] is not None
    assert "Run #" in pack["session_memory"]["rolling_summary"]

    # Transition work item to READY_FOR_REVIEW -> DONE by human and verify episodic memory note is proposed
    wi_svc.transition_status(wi.id, WorkItemStatus.READY_FOR_REVIEW, actor=ActorType.HUMAN)
    wi_svc.transition_status(wi.id, WorkItemStatus.DONE, actor=ActorType.HUMAN)

    approvals = ApprovalService(db_conn, vault_root=settings.vault_root).list_approvals(proj.id)
    episode_proposals = [
        a for a in approvals
        if a.proposal_type == ProposalType.WRITE_OBSIDIAN_NOTE
        and "Episodes/" in a.payload_json
    ]
    assert len(episode_proposals) == 1
    ep_payload = json.loads(episode_proposals[0].payload_json)
    assert ep_payload["rel_path"].endswith(f"Episodes/{wi.slug}-episode.md")
    assert "Episode: Fix SQLite WAL lock contention" in ep_payload["content"]
