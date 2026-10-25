"""Stage 9 tests: Read-only obsidian-mcp and proposal-only companion-mcp servers."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sqlite3

import pytest

from app.config import Settings
from app.mcp.companion_server import create_companion_server
from app.mcp.jsonrpc import JSONRPCServer
from app.mcp.obsidian_server import create_obsidian_server
from app.models import (
    ApprovalStatus,
    ProposalType,
    RunStatus,
    TraceEventType,
    WorkflowType,
)
from app.services.projects import ProjectService
from app.services.runs import RunService


def _send_rpc(server: JSONRPCServer, method: str, params: dict | None = None, req_id: int = 1) -> dict:
    req = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        req["params"] = params
    resp = server.handle_request(req)
    assert resp is not None
    return resp


def test_obsidian_mcp_handshake_and_read_only_tools_list(temp_obsidian_vault: Path) -> None:
    server = create_obsidian_server(temp_obsidian_vault)

    # 1. Initialize
    init_resp = _send_rpc(server, "initialize", {"protocolVersion": "2024-11-05"})
    assert "result" in init_resp
    assert init_resp["result"]["serverInfo"]["name"] == "tessella-obsidian-mcp"

    # 2. Tools list
    tools_resp = _send_rpc(server, "tools/list")
    assert "result" in tools_resp
    tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
    assert set(tool_names) == {
        "list_notes",
        "read_note",
        "search_notes",
        "read_project_context",
    }
    # Strict invariant: zero write/append/delete tools
    for forbidden in ("write_note", "append_note", "delete_note", "rename_note", "edit_note"):
        assert forbidden not in tool_names


def test_obsidian_mcp_read_and_search_operations(temp_obsidian_vault: Path) -> None:
    server = create_obsidian_server(temp_obsidian_vault)

    # list_notes
    list_resp = _send_rpc(server, "tools/call", {"name": "list_notes", "arguments": {"project_folder": "Projects/Alpha"}})
    assert list_resp["result"]["isError"] is False
    notes_data = json.loads(list_resp["result"]["content"][0]["text"])
    rel_paths = [n["rel_path"] for n in notes_data]
    assert "Projects/Alpha/Overview.md" in rel_paths
    assert "Projects/Alpha/Decisions.md" in rel_paths
    # Dotfiles and .trash must be excluded
    for p in rel_paths:
        assert not p.startswith(".")
        assert ".trash" not in p
        assert ".obsidian" not in p

    # read_note
    read_resp = _send_rpc(
        server,
        "tools/call",
        {"name": "read_note", "arguments": {"rel_path": "Projects/Alpha/Overview.md"}},
    )
    assert read_resp["result"]["isError"] is False
    note_obj = json.loads(read_resp["result"]["content"][0]["text"])
    assert note_obj["rel_path"] == "Projects/Alpha/Overview.md"
    assert "Alpha Overview" in note_obj["title"] or "Overview" in note_obj["title"]
    assert len(note_obj["sha256"]) == 64

    # search_notes
    search_resp = _send_rpc(
        server,
        "tools/call",
        {"name": "search_notes", "arguments": {"query": "sqlite3", "project_folder": "Projects/Alpha"}},
    )
    assert search_resp["result"]["isError"] is False
    search_results = json.loads(search_resp["result"]["content"][0]["text"])
    assert len(search_results) >= 1
    assert any("Decisions.md" in r["rel_path"] for r in search_results)

    # read_project_context
    context_resp = _send_rpc(
        server,
        "tools/call",
        {"name": "read_project_context", "arguments": {"project_obsidian_path": "Projects/Alpha"}},
    )
    assert context_resp["result"]["isError"] is False
    ctx_data = json.loads(context_resp["result"]["content"][0]["text"])
    assert ctx_data["configured"] is True
    assert len(ctx_data["notes"]) >= 3


def test_obsidian_mcp_blocks_path_escapes_and_forbidden_tools(temp_obsidian_vault: Path) -> None:
    server = create_obsidian_server(temp_obsidian_vault)

    # Attempt path escape via read_note
    escape_resp = _send_rpc(
        server,
        "tools/call",
        {"name": "read_note", "arguments": {"rel_path": "../outside.md"}},
    )
    assert escape_resp["result"]["isError"] is True
    err_text = escape_resp["result"]["content"][0]["text"].lower()
    assert any(term in err_text for term in ("escapes", "relative", "forbidden", "traversal"))

    # Attempt protected directory
    trash_resp = _send_rpc(
        server,
        "tools/call",
        {"name": "read_note", "arguments": {"rel_path": ".trash/deleted.md"}},
    )
    assert trash_resp["result"]["isError"] is True

    # Calling any mutation tool fails
    write_resp = _send_rpc(
        server,
        "tools/call",
        {"name": "write_note", "arguments": {"rel_path": "Projects/Alpha/Hack.md", "content": "pwn"}},
    )
    assert write_resp["result"]["isError"] is True
    assert "not found" in write_resp["result"]["content"][0]["text"].lower()


def test_companion_mcp_handshake_and_proposal_tools_list(db_conn: sqlite3.Connection) -> None:
    server = create_companion_server(db_conn)

    init_resp = _send_rpc(server, "initialize")
    assert init_resp["result"]["serverInfo"]["name"] == "tessella-companion-mcp"

    tools_resp = _send_rpc(server, "tools/list")
    tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
    assert set(tool_names) == {
        "ask_user",
        "propose_task",
        "propose_obsidian_note",
        "propose_plan",
        "propose_work_item",
    }


def test_companion_mcp_proposal_only_invariants(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_obsidian_vault: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha", focus=True
    )
    runs = RunService(db_conn, vault_root=temp_obsidian_vault)
    run = runs.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.PLAN,
        execution_mode="READ_ONLY",
        start_immediately=True,
    )

    server = create_companion_server(
        db_conn,
        vault_root=temp_obsidian_vault,
        default_project_id=proj.id,
        default_run_id=run.id,
    )

    # 1. ask_user
    q_resp = _send_rpc(
        server,
        "tools/call",
        {"name": "ask_user", "arguments": {"question": "Should we use WAL mode?"}},
    )
    assert q_resp["result"]["isError"] is False
    traces = runs.list_traces(run.id)
    assert any(t.event_type == TraceEventType.QUESTION for t in traces)

    # 2. propose_task
    task_resp = _send_rpc(
        server,
        "tools/call",
        {"name": "propose_task", "arguments": {"title": "Implement caching", "description": "Add memory cache"}},
    )
    assert task_resp["result"]["isError"] is False
    t_obj = json.loads(task_resp["result"]["content"][0]["text"])
    assert t_obj["proposal_type"] == "create_task"
    assert t_obj["status"] == "PENDING"

    # Invariant: NO tasks created in tasks table yet!
    tasks_count = db_conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    assert tasks_count == 0

    # 3. propose_obsidian_note with expected_sha256
    note_resp = _send_rpc(
        server,
        "tools/call",
        {
            "name": "propose_obsidian_note",
            "arguments": {
                "rel_path": "Projects/Alpha/NewNote.md",
                "content": "# New Note\nProposed note content\napi_key=sk-proj-supersecretkey1234567890",
                "expected_sha256": "",
                "title": "New Note",
                "note_type": "finding",
            },
        },
    )
    assert note_resp["result"]["isError"] is False
    n_obj = json.loads(note_resp["result"]["content"][0]["text"])
    assert n_obj["proposal_type"] == "write_obsidian_note"

    # Invariant: file NOT yet created in vault!
    assert not (temp_obsidian_vault / "Projects" / "Alpha" / "NewNote.md").exists()

    # Invariant: secret redacted in approvals table!
    approval_row = db_conn.execute("SELECT payload_json FROM approvals WHERE id = ?", (n_obj["approval_id"],)).fetchone()
    assert "sk-proj-" not in approval_row["payload_json"]
    assert "[REDACTED]" in approval_row["payload_json"]

    # 4. propose_plan
    plan_resp = _send_rpc(
        server,
        "tools/call",
        {
            "name": "propose_plan",
            "arguments": {
                "title": "M2 Roadmap Plan",
                "description": "Step by step rollout",
                "steps": ["Setup MCP", "Implement atomic writer", "Build diff UI"],
            },
        },
    )
    assert plan_resp["result"]["isError"] is False
    p_obj = json.loads(plan_resp["result"]["content"][0]["text"])
    assert p_obj["proposal_type"] == "propose_plan"
    assert p_obj["steps_count"] == 3

    # Invariant: still 0 tasks in tasks table!
    assert db_conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0

    # 5. propose_work_item
    wi_resp = _send_rpc(
        server,
        "tools/call",
        {
            "name": "propose_work_item",
            "arguments": {"title": "Refactor router", "kind": "refactor"},
        },
    )
    assert wi_resp["result"]["isError"] is False
    w_obj = json.loads(wi_resp["result"]["content"][0]["text"])
    assert w_obj["proposal_type"] == "create_work_item"

    # Invariant: no new work item created in work_items table yet!
    wi_count = db_conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0]
    assert wi_count == 0


def test_mcp_jsonrpc_stdio_framing_and_content_length(temp_obsidian_vault: Path) -> None:
    server = create_obsidian_server(temp_obsidian_vault)

    # Test newline-delimited JSON
    ndjson_in = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}) + "\n")
    ndjson_out = io.StringIO()
    server.run_stdio(stdin=ndjson_in, stdout=ndjson_out)
    resp1 = json.loads(ndjson_out.getvalue().strip())
    assert resp1["id"] == 10
    assert resp1["result"] == {}

    # Test Content-Length framing (LSP style)
    body = json.dumps({"jsonrpc": "2.0", "id": 20, "method": "ping"})
    cl_stream = io.StringIO(f"Content-Length: {len(body)}\r\n\r\n{body}")
    cl_out = io.StringIO()
    server.run_stdio(stdin=cl_stream, stdout=cl_out)
    resp2 = json.loads(cl_out.getvalue().strip())
    assert resp2["id"] == 20
    assert resp2["result"] == {}
