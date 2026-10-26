"""Tests for Antigravity CLI adapter, runtime MCP plugin, UI tasks/adapter routes, and desktop launcher."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys

from fastapi.testclient import TestClient
import pytest

from app.agents import AgentRunRequest, AntigravityAgentAdapter
from app.agents.antigravity import parse_antigravity_output
from app.cli import build_parser, main as cli_main
from app.config import Settings
from app.desktop import build_desktop_window_command, find_app_mode_browser
from app.main import create_app
from app.models import ExecutionMode, ProposalType, RunStatus, TraceEventType, WorkflowType
from app.services import SecurityViolationError, ValidationError
from app.services.projects import ProjectService
from app.services.runs import RunService


def test_parse_antigravity_json_and_ndjson_outputs() -> None:
    # 1. Standard agy --output-format json envelope
    raw_json = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "duration_ms": 940,
            "result": "Implemented Antigravity adapter.\n```json\n{\"proposals\": [{\"proposal_type\": \"create_task\", \"payload\": {\"title\": \"Add docs\"}}]}\n```",
            "conversation_id": "agy-conv-12345",
            "model": "gemini-pro",
            "usage": {"input_tokens": 812, "output_tokens": 204},
        }
    )
    parsed = parse_antigravity_output(raw_json)
    assert parsed.native_session_id == "agy-conv-12345"
    assert parsed.prompt_tokens == 812
    assert parsed.completion_tokens == 204
    assert parsed.model_name == "gemini-pro"
    assert len(parsed.proposals) == 1
    assert parsed.proposals[0].proposal_type == ProposalType.CREATE_TASK
    assert parsed.proposals[0].payload["title"] == "Add docs"

    # 2. Error envelope redacts secrets and raises RuntimeError
    err_json = json.dumps(
        {
            "type": "result",
            "is_error": True,
            "error": "Auth failed with key sk-live-1234567890abcdefghijklmnop",
        }
    )
    with pytest.raises(RuntimeError) as exc_info:
        parse_antigravity_output(err_json)
    assert "sk-live-" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


def test_antigravity_adapter_rejects_flag_injection_and_invalid_effort() -> None:
    with pytest.raises(ValidationError, match="Invalid Antigravity effort"):
        AntigravityAgentAdapter(effort="ultra-turbo")

    with pytest.raises(SecurityViolationError, match="must not begin with '-'"):
        AntigravityAgentAdapter(model_name="--dangerously-skip-permissions")

    adapter = AntigravityAgentAdapter(binary_path=sys.executable)
    bad_req = AgentRunRequest(
        project_id=1,
        workflow_type=WorkflowType.ASK,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Ping",
        native_session_id="--evil-flag",
    )
    with pytest.raises(SecurityViolationError, match="must not begin with '-'"):
        adapter.execute(bad_req)


def test_antigravity_adapter_executes_sandboxed_with_ephemeral_plugin(tmp_path: Path) -> None:
    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(
        r'''
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
assert "--print" in args
assert "--output-format" in args and args[args.index("--output-format") + 1] == "json"
assert "--sandbox" in args
assert "--dangerously-skip-permissions" not in args

mode_val = args[args.index("--mode") + 1]
add_dir = Path(args[args.index("--add-dir") + 1])
plugin_json = add_dir / ".agents" / "plugins" / "tessella-runtime" / "plugin.json"
mcp_json = add_dir / ".agents" / "plugins" / "tessella-runtime" / "mcp_config.json"
assert plugin_json.exists()
assert mcp_json.exists()
mcp_cfg = json.loads(mcp_json.read_text(encoding="utf-8"))
assert "tessella-obsidian" in mcp_cfg["mcpServers"]
assert "tessella-companion" in mcp_cfg["mcpServers"]

print(json.dumps({
    "type": "result",
    "is_error": False,
    "result": f"Ran in mode={mode_val}",
    "conversation_id": "agy-conv-abc",
    "usage": {"input_tokens": 300, "output_tokens": 95},
}))
'''.strip(),
        encoding="utf-8",
    )

    if sys.platform == "win32":
        launcher = tmp_path / "fake_agy.cmd"
        launcher.write_text(f'@"{sys.executable}" "{fake_agy}" %*\n', encoding="utf-8")
    else:
        launcher = tmp_path / "fake_agy.sh"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_agy}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)

    repo_cwd = tmp_path / "clean_repo"
    repo_cwd.mkdir()
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    db_file = tmp_path / "tessella.db"
    db_file.write_text("", encoding="utf-8")

    adapter = AntigravityAgentAdapter(
        binary_path=str(launcher),
        effort="high",
        vault_root=vault_dir,
        db_path=db_file,
        run_id=42,
    )

    # 1. READ_ONLY uses --mode plan and leaves target repo completely clean
    ro_res = adapter.execute(
        AgentRunRequest(
            project_id=1,
            workflow_type=WorkflowType.PLAN,
            execution_mode=ExecutionMode.READ_ONLY,
            working_directory=str(repo_cwd),
            prompt_text="Propose architecture plan",
        )
    )
    assert "mode=plan" in ro_res.summary_text
    assert ro_res.native_session_id == "agy-conv-abc"
    assert ro_res.prompt_tokens == 300
    assert ro_res.completion_tokens == 95
    assert list(repo_cwd.iterdir()) == []

    # 2. WORKSPACE_WRITE uses --mode accept-edits
    rw_res = adapter.execute(
        AgentRunRequest(
            project_id=1,
            work_item_id=5,
            workflow_type=WorkflowType.CONTINUE,
            execution_mode=ExecutionMode.WORKSPACE_WRITE,
            working_directory=str(repo_cwd),
            prompt_text="Implement feature",
        )
    )
    assert "mode=accept-edits" in rw_res.summary_text


def test_mcp_question_recorded_during_turn_pauses_run_automatically(
    db_conn: sqlite3.Connection,
    settings: Settings,
) -> None:
    from app.agents.base import AgentRunResult, CodingAgentAdapter

    proj = ProjectService(db_conn, settings).register_project(
        name="MCP Pause Project", repo_path="$CODE_ROOT/alpha-app"
    )
    runs_svc = RunService(db_conn, settings=settings)
    run = runs_svc.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.ASK,
        execution_mode=ExecutionMode.READ_ONLY,
        adapter_name="antigravity",
        prompt_text="Ambiguous request",
        start_immediately=True,
    )

    class _McpSideChannelAdapter(CodingAgentAdapter):
        @property
        def name(self) -> str:
            return "antigravity"

        def execute(self, request: AgentRunRequest) -> AgentRunResult:
            # Simulate companion-mcp recording ask_user directly into SQLite during CLI turn
            runs_svc.record_trace(
                run.id,
                TraceEventType.QUESTION,
                {"question": "Should we target Windows 11 only?"},
            )
            return AgentRunResult(
                summary_text="Waiting for user clarification.",
                native_session_id="agy-conv-pause-1",
                model_name="agy-pro",
            )

    finalized = runs_svc.execute_with_adapter(run.id, _McpSideChannelAdapter())
    assert finalized.status == RunStatus.PAUSED_ON_USER
    assert finalized.model_name == "agy-pro"


def test_ui_adapter_switch_tasks_and_antigravity_conversation_resume(
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "agy_turns.json"
    fake_agy = tmp_path / "fake_agy_turns.py"
    fake_agy.write_text(
        f"""
import json, sys
from pathlib import Path

args = sys.argv[1:]
conv = args[args.index("--conversation") + 1] if "--conversation" in args else None
st = Path({str(state_file)!r})
calls = json.loads(st.read_text(encoding="utf-8")) if st.exists() else []
calls.append({{"conv": conv, "mode": args[args.index("--mode") + 1]}})
st.write_text(json.dumps(calls), encoding="utf-8")

if len(calls) == 1:
    print(json.dumps({{
        "type": "result",
        "is_error": False,
        "result": "Asking clarification question",
        "conversation_id": "agy-session-900",
        "questions": ["Use dark theme?"],
    }}))
else:
    print(json.dumps({{
        "type": "result",
        "is_error": False,
        "result": "Completed dark theme implementation",
        "conversation_id": conv or "missing",
        "usage": {{"input_tokens": 500, "output_tokens": 180}},
    }}))
""".strip(),
        encoding="utf-8",
    )

    if sys.platform == "win32":
        launcher = tmp_path / "fake_agy_turns.cmd"
        launcher.write_text(f'@"{sys.executable}" "{fake_agy}" %*\n', encoding="utf-8")
    else:
        launcher = tmp_path / "fake_agy_turns.sh"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_agy}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)

    agy_settings = replace(settings, agy_bin=str(launcher))
    app = create_app(agy_settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{agy_settings.port}")
    client.get("/")
    headers = {
        "Origin": f"http://127.0.0.1:{agy_settings.port}",
        "Accept": "application/json",
    }

    # 1. Register project as noop, then switch to antigravity via POST /projects/{id}/adapter
    p_resp = client.post(
        "/projects",
        json={"name": "Self Improve Tessella", "repo_path": "$CODE_ROOT/alpha-app", "preferred_adapter": "noop", "focus": True},
        headers=headers,
    )
    assert p_resp.status_code == 201
    proj_id = p_resp.json()["id"]

    sw_resp = client.post(
        f"/projects/{proj_id}/adapter",
        json={"preferred_adapter": "agy"},
        headers=headers,
    )
    assert sw_resp.status_code == 200
    assert sw_resp.json()["preferred_adapter"] == "antigravity"

    # 2. Create and toggle task via /tasks routes
    t_resp = client.post("/tasks", json={"project_id": proj_id, "title": "Polish CSS"}, headers=headers)
    assert t_resp.status_code == 201
    task_id = t_resp.json()["id"]
    assert t_resp.json()["status"] == "OPEN"

    tog_resp = client.post(f"/tasks/{task_id}/toggle", headers=headers)
    assert tog_resp.status_code == 200
    assert tog_resp.json()["status"] == "DONE"

    # 3. Create coding work item -> Continue Coding -> Answer & Resume preserves --conversation agy-session-900
    wi_resp = client.post(
        "/work-items",
        json={"project_id": proj_id, "title": "Enhance UI", "kind": "feature"},
        headers=headers,
    )
    wi_id = wi_resp.json()["id"]

    c_resp = client.post(f"/work-items/{wi_id}/continue", json={"prompt_text": ""}, headers=headers)
    assert c_resp.status_code == 201
    r1 = c_resp.json()
    assert r1["adapter_name"] == "antigravity"
    assert r1["status"] == "PAUSED_ON_USER"

    a_resp = client.post(f"/runs/{r1['id']}/answer", json={"answer": "Yes, dark slate."}, headers=headers)
    assert a_resp.status_code == 200
    r2 = a_resp.json()
    assert r2["status"] == "COMPLETED"
    assert r2["prompt_tokens"] == 500
    assert r2["completion_tokens"] == 180

    recorded = json.loads(state_file.read_text(encoding="utf-8"))
    assert recorded == [
        {"conv": None, "mode": "accept-edits"},
        {"conv": "agy-session-900", "mode": "accept-edits"},
    ]


def test_desktop_launcher_helpers_and_cli_update_subcommand(
    settings: Settings,
    temp_git_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_browser = tmp_path / "fake_edge.exe"
    fake_browser.write_text("", encoding="utf-8")
    monkeypatch.setenv("TESSELLA_DESKTOP_BIN", str(fake_browser))
    assert find_app_mode_browser() == str(fake_browser)

    cmd = build_desktop_window_command(str(fake_browser), "http://127.0.0.1:8780", tmp_path / "prof")
    assert cmd[0] == str(fake_browser)
    assert "--app=http://127.0.0.1:8780" in cmd
    assert "--disable-extensions" in cmd

    parser = build_parser()
    parsed_app = parser.parse_args(["app"])
    assert parsed_app.command == "app"

    assert cli_main(["init"], settings=settings) == 0
    assert (
        cli_main(
            ["project", "add", "CLI Update Test", "--repo", "$CODE_ROOT/alpha-app", "--alias", "cup", "--focus"],
            settings=settings,
        )
        == 0
    )
    assert cli_main(["project", "update", "cup", "--adapter", "antigravity"], settings=settings) == 0


def test_seed_obsidian_docs_queues_human_gated_proposals(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    (temp_git_repo / "AGENTS.md").write_text("# Safety Guidelines\nNever push automatically.\n", encoding="utf-8")
    docs_dir = temp_git_repo / "docs"
    docs_dir.mkdir(exist_ok=True)
    (docs_dir / "ARCHITECTURE.md").write_text("# Architecture\nLocal-first companion.\n", encoding="utf-8")
    (docs_dir / "DECISIONS.md").write_text("# Decisions\nPlain sqlite3 WAL.\n", encoding="utf-8")

    proj_svc = ProjectService(db_conn, settings)
    proj = proj_svc.register_project(
        name="Seed Vault Test",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/SeedTest",
        focus=True,
    )

    queued_ids = proj_svc.seed_obsidian_docs_proposals(proj.id)
    assert len(queued_ids) == 3

    #Vault files are NOT written yet until human approves!
    assert not (temp_obsidian_vault / "Projects/SeedTest/Overview.md").exists()

    from app.services.approvals import ApprovalService

    ap_svc = ApprovalService(db_conn, vault_root=temp_obsidian_vault)
    for aid in queued_ids:
        ap_svc.approve(aid)

    assert (temp_obsidian_vault / "Projects/SeedTest/Overview.md").exists()
    assert (temp_obsidian_vault / "Projects/SeedTest/Findings.md").exists()
    assert (temp_obsidian_vault / "Projects/SeedTest/Decisions.md").exists()

