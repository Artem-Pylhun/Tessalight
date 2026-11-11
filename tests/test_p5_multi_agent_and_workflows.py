"""Tests for Phase P5: ClaudeCodeAdapter, RoleRouter, Automated Diff Reviewer, HandoffPackets, WorkflowGraph, and A2A Protocol."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

import pytest

from app.agents.base import AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.agents.claude_code import ClaudeCodeAdapter
from app.agents.noop import NoopAgentAdapter
from app.api.routes_a2a import (
    A2AMessageEnvelope,
    build_agent_card,
    handle_a2a_jsonrpc,
    map_run_status_to_a2a_state,
)
from app.config import Settings
from app.models import (
    ActorType,
    ExecutionMode,
    ProposalType,
    RunStatus,
    WorkItemStatus,
    WorkflowType,
)
from app.services.approvals import ApprovalService
from app.services.pr_comments import PRCommentService
from app.services.projects import ProjectService, normalize_adapter_name
from app.services.router import AgentRole, HandoffPacketService, RoleRouter
from app.services.work_items import WorkItemService
from app.services.workflow_graph import WorkflowGraphService, WorkflowNode
from app.services.worktrees import WorktreeService


def test_p5_claude_code_adapter_command_and_execution(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    tmp_path: Path,
) -> None:
    """Verify ClaudeCodeAdapter CLI flags, tool restrictions, and JSON output parsing."""
    assert normalize_adapter_name("claude") == "claude_code"
    proj = ProjectService(db_conn, settings).register_project(
        name="ClaudeProj",
        repo_path="$CODE_ROOT/alpha-app",
        preferred_adapter="claude",
    )
    assert proj.preferred_adapter == "claude_code"

    mock_claude = tmp_path / "mock_claude.py"
    mock_claude.write_text(
        "import json, sys\n"
        "prompt = sys.stdin.read()\n"
        "assert 'Inspect architecture' in prompt\n"
        "def emit(o): print(json.dumps(o), flush=True)\n"
        "emit({'type': 'system', 'subtype': 'init', 'session_id': 'claude-sess-42', 'model': 'claude-haiku-test'})\n"
        "emit({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'Analysed '}}})\n"
        "emit({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'repository'}}})\n"
        "emit({'type': 'result', 'subtype': 'success', 'is_error': False,\n"
        "      'result': 'Analysed repository cleanly via Claude Code', 'session_id': 'claude-sess-42',\n"
        "      'total_cost_usd': 0.0123, 'usage': {'input_tokens': 300, 'cache_read_input_tokens': 10, 'output_tokens': 95}})\n",
        encoding="utf-8",
    )

    adapter = ClaudeCodeAdapter(
        binary_path=str(mock_claude),
        model_name="claude-3-7-sonnet",
        db_path=settings.db_path,
        vault_root=settings.vault_root,
    )

    ro_req = AgentRunRequest(
        project_id=proj.id,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Inspect architecture",
        working_directory=str(temp_git_repo),
        native_session_id="prev-sess-1",
    )
    ro_cmd = adapter.build_command(ro_req, rendered_prompt="Prompt")
    assert "--output-format" in ro_cmd
    assert "--resume" in ro_cmd
    allowed_idx = ro_cmd.index("--allowedTools") + 1
    assert "Edit" not in ro_cmd[allowed_idx]
    assert "Bash" not in ro_cmd[allowed_idx]

    rw_req = AgentRunRequest(
        project_id=proj.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        prompt_text="Implement change",
        working_directory=str(temp_git_repo),
    )
    rw_cmd = adapter.build_command(rw_req, rendered_prompt="Prompt")
    rw_allowed = rw_cmd[rw_cmd.index("--allowedTools") + 1]
    assert "Edit" in rw_allowed and "Write" in rw_allowed

    # Safety flags: never prompt, deny git push/merge/rebase, prompt travels over stdin.
    assert ro_cmd[ro_cmd.index("--permission-mode") + 1] == "dontAsk"
    assert ro_cmd[ro_cmd.index("--tools") + 1] == "Read,Grep,Glob"
    denied = ro_cmd[ro_cmd.index("--disallowedTools") + 1]
    for blocked in ("git push", "git merge", "git rebase"):
        assert blocked in denied
    assert "Prompt" not in ro_cmd
    assert "Bash(git push:*)" not in rw_allowed
    assert "Bash(uv run pytest:*)" in rw_allowed

    chunks: list[str] = []
    streaming_req = AgentRunRequest(
        project_id=proj.id,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Inspect architecture",
        working_directory=str(temp_git_repo),
        native_session_id="prev-sess-1",
        output_sink=lambda text, kind="text": chunks.append(text),
    )
    res = adapter.execute(streaming_req)
    assert "".join(chunks) == "Analysed repository"
    assert "Analysed repository cleanly" in res.summary_text
    assert res.native_session_id == "claude-sess-42"
    assert res.prompt_tokens == 310
    assert res.completion_tokens == 95
    assert res.cost_usd == pytest.approx(0.0123)
    assert res.model_name == "claude-haiku-test"


def test_p5_claude_code_adapter_reports_cli_errors(tmp_path: Path) -> None:
    mock_claude = tmp_path / "mock_claude_err.py"
    mock_claude.write_text(
        "import json, sys\n"
        "sys.stdin.read()\n"
        "print(json.dumps({'type': 'result', 'subtype': 'error_max_turns', 'is_error': True, 'result': ''}))\n",
        encoding="utf-8",
    )
    adapter = ClaudeCodeAdapter(binary_path=str(mock_claude))
    with pytest.raises(RuntimeError, match="error_max_turns"):
        adapter.execute(
            AgentRunRequest(
                project_id=1,
                workflow_type=WorkflowType.ASK,
                execution_mode=ExecutionMode.READ_ONLY,
                prompt_text="hi",
            )
        )


def test_p5_claude_code_defaults_to_haiku(settings: Settings) -> None:
    from app.agents.factory import build_adapter

    adapter = build_adapter("claude", settings, run_id=5)
    assert isinstance(adapter, ClaudeCodeAdapter)
    assert adapter.model_name == "haiku"


class _MockReviewAdapter(CodingAgentAdapter):
    name = "mock_reviewer"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        findings_json = json.dumps(
            [
                {
                    "file_path": "app.py",
                    "line_number": 2,
                    "comment_text": "Avoid hardcoded magic number; extract constant.",
                }
            ]
        )
        return AgentRunResult(
            summary_text=f"Review complete:\n```json\n{findings_json}\n```",
            assistant_messages=[f"```json\n{findings_json}\n```"],
            model_name="mock-reviewer-v1",
        )


def test_p5_role_router_automated_reviewer_and_handoff_packets(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    """Verify RoleRouter maps roles, executes automated READ_ONLY diff reviews, and persists PR comments + HandoffPackets."""
    assert RoleRouter.resolve_role(WorkflowType.PLAN, ExecutionMode.READ_ONLY) == AgentRole.PLANNER
    assert RoleRouter.resolve_role(WorkflowType.CONTINUE, ExecutionMode.WORKSPACE_WRITE) == AgentRole.CODER
    assert RoleRouter.resolve_role(WorkflowType.REVIEW, ExecutionMode.READ_ONLY) == AgentRole.REVIEWER

    proj = ProjectService(db_conn, settings).register_project(
        name="RouterProj",
        repo_path="$CODE_ROOT/alpha-app",
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id,
        title="Add app module",
        kind="feature",
    )
    wt_svc = WorktreeService(db_conn, settings)
    wi = wt_svc.ensure_worktree(wi.id)
    assert wi.worktree_path is not None
    (Path(wi.worktree_path) / "app.py").write_text("x = 1\ny = 9999\n", encoding="utf-8")

    router = RoleRouter(
        db_conn,
        settings,
        role_adapters={AgentRole.REVIEWER: _MockReviewAdapter()},
    )
    review_run, comments, packet = router.run_automated_review(wi.id)

    assert review_run.workflow_type == WorkflowType.REVIEW
    assert review_run.execution_mode == ExecutionMode.READ_ONLY
    assert len(comments) == 1
    assert comments[0].file_path == "app.py"
    assert comments[0].line_number == 2
    assert "[Agent Reviewer]" in comments[0].comment_text

    persisted_comments = PRCommentService(db_conn).list_comments(wi.id)
    assert len(persisted_comments) == 1

    packets = HandoffPacketService(db_conn).list_packets_for_work_item(wi.id)
    assert len(packets) == 1
    assert packets[0].id == packet.id
    assert packets[0].from_role == "coder"
    assert packets[0].to_role == "reviewer"
    artifacts = json.loads(packets[0].artifacts_json)
    assert len(artifacts[0]["sha256"]) == 64


def test_p5_workflow_graph_inspection_and_parallel_research_fan_out(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    """Verify WorkflowGraphService tracks human gates and executes parallel READ_ONLY research runs."""
    proj = ProjectService(db_conn, settings).register_project(
        name="GraphProj",
        repo_path="$CODE_ROOT/alpha-app",
    )
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(
        project_id=proj.id,
        title="Workflow Graph Feature",
        kind="feature",
    )

    graph_svc = WorkflowGraphService(db_conn, settings)
    st0 = graph_svc.inspect_workflow_state(wi.id)
    assert st0["current_node"] == str(WorkflowNode.INTAKE)

    # Create a pending plan proposal -> moves to HUMAN_APPROVAL_GATE
    approvals = ApprovalService(db_conn, vault_root=settings.vault_root)
    prop = approvals.propose(
        project_id=proj.id,
        work_item_id=wi.id,
        proposal_type=ProposalType.PROPOSE_PLAN,
        payload={"title": "Graph Plan", "steps": [{"title": "Step 1"}]},
    )
    st1 = graph_svc.inspect_workflow_state(wi.id)
    assert st1["current_node"] == str(WorkflowNode.HUMAN_APPROVAL_GATE)
    assert st1["is_human_gate"] is True

    # Approve plan -> moves to IMPLEMENT_VERIFY_LOOP
    approvals.approve(prop.id)
    st2 = graph_svc.inspect_workflow_state(wi.id)
    assert st2["current_node"] == str(WorkflowNode.IMPLEMENT_VERIFY_LOOP)

    # Parallel READ_ONLY research fan-out
    parallel_runs = graph_svc.run_parallel_research(
        proj.id,
        prompts=[
            "Research module A structure",
            "Research module B dependencies",
            "Research test coverage gaps",
        ],
        adapter=NoopAgentAdapter(),
        work_item_id=wi.id,
        working_directory=str(temp_git_repo),
    )
    assert len(parallel_runs) == 3
    assert all(r.status == RunStatus.COMPLETED for r in parallel_runs)
    assert all(r.execution_mode == ExecutionMode.READ_ONLY for r in parallel_runs)


def test_p5_a2a_agent_card_and_jsonrpc_lifecycle(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    """Verify A2A Agent Card, state mapping, and JSON-RPC tasks/send, tasks/get, and tasks/cancel."""
    assert map_run_status_to_a2a_state(RunStatus.QUEUED) == "submitted"
    assert map_run_status_to_a2a_state(RunStatus.RUNNING) == "working"
    assert map_run_status_to_a2a_state(RunStatus.PAUSED_ON_USER) == "input-required"
    assert map_run_status_to_a2a_state(RunStatus.COMPLETED) == "completed"
    assert map_run_status_to_a2a_state(RunStatus.FAILED) == "failed"
    assert map_run_status_to_a2a_state(RunStatus.CANCELLED) == "canceled"

    card = build_agent_card(settings)
    assert card["name"] == "Tessella Project Companion"
    assert len(card["skills"]) >= 3

    proj = ProjectService(db_conn, settings).register_project(
        name="A2AProj",
        repo_path="$CODE_ROOT/alpha-app",
        focus=True,
    )

    # 1. tasks/send (synchronous execution)
    send_resp = handle_a2a_jsonrpc(
        db_conn,
        settings,
        {
            "jsonrpc": "2.0",
            "id": "req-1",
            "method": "tasks/send",
            "params": {
                "project_id": proj.id,
                "message": {"role": "user", "parts": [{"type": "text", "text": "Inspect repo via A2A"}]},
            },
        },
    )
    assert send_resp["result"]["status"]["state"] == "completed"
    task_id = send_resp["result"]["id"]

    # 2. tasks/get
    get_resp = handle_a2a_jsonrpc(
        db_conn,
        settings,
        {"jsonrpc": "2.0", "id": "req-2", "method": "tasks/get", "params": {"id": task_id}},
    )
    assert get_resp["result"]["id"] == task_id
    assert get_resp["result"]["status"]["state"] == "completed"

    # 3. tasks/send async (execute_sync=False) + tasks/cancel
    send_async = handle_a2a_jsonrpc(
        db_conn,
        settings,
        {
            "jsonrpc": "2.0",
            "id": "req-3",
            "method": "tasks/send",
            "params": {
                "project_id": proj.id,
                "execute_sync": False,
                "message": {"role": "user", "parts": [{"type": "text", "text": "Long A2A task"}]},
            },
        },
    )
    async_tid = send_async["result"]["id"]
    assert send_async["result"]["status"]["state"] == "working"

    cancel_resp = handle_a2a_jsonrpc(
        db_conn,
        settings,
        {"jsonrpc": "2.0", "id": "req-4", "method": "tasks/cancel", "params": {"id": async_tid}},
    )
    assert cancel_resp["result"]["status"]["state"] == "canceled"
