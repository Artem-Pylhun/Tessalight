"""Phase P0 verification tests for critical correctness bugs B1–B9."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import sys

import pytest

from app.agents.antigravity import _compose_agy_prompt
from app.agents.base import AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.agents.hermes import (
    HermesAgentAdapter,
    extract_and_apply_workspace_writes,
    render_context_pack_to_prompt,
)
from app.config import Settings
from app.models import ExecutionMode, RunStatus, TaskStatus, WorkflowType
from app.services.context_packer import ContextPacker, UNTRUSTED_CONTENT_WARNING
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService


class _SuccessNoopAdapter(CodingAgentAdapter):
    @property
    def name(self) -> str:
        return "noop"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        return AgentRunResult(
            summary_text="Completed step.",
            assistant_messages=["Completed step."],
            model_name="noop-test",
        )


class _WritingAdapter(CodingAgentAdapter):
    """Edits a file in the run's worktree (a write step that really changes something)."""

    @property
    def name(self) -> str:
        return "noop"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        (Path(request.working_directory) / "step_output.txt").write_text("changed", encoding="utf-8")
        return AgentRunResult(
            summary_text="Completed step.",
            assistant_messages=["Completed step."],
            model_name="noop-test",
        )


def test_b1_plan_run_does_not_mark_tasks_done_or_commit(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="B1 Plan Project", repo_path="$CODE_ROOT/alpha-app"
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="Add search", kind="feature"
    )
    task_svc = TaskService(db_conn)
    t1 = task_svc.create_task(project_id=proj.id, work_item_id=wi.id, title="Step 1")
    t2 = task_svc.create_task(project_id=proj.id, work_item_id=wi.id, title="Step 2")

    run_svc = RunService(db_conn, settings=settings)
    plan_run = run_svc.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.PLAN,
        execution_mode=ExecutionMode.READ_ONLY,
        working_directory=str(temp_git_repo),
        prompt_text="Propose a plan",
        start_immediately=True,
    )
    completed = run_svc.execute_with_adapter(plan_run.id, _SuccessNoopAdapter())
    assert completed.status == RunStatus.COMPLETED

    # Neither task should be marked DONE by a PLAN run
    assert task_svc.get_task(t1.id).status == TaskStatus.OPEN
    assert task_svc.get_task(t2.id).status == TaskStatus.OPEN


def test_b1_and_b8_single_task_run_marks_only_target_task_done(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="B8 Task FK Project", repo_path="$CODE_ROOT/alpha-app"
    )
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(
        project_id=proj.id, title="Granular tasks", kind="feature"
    )
    wi_svc.transition_status_flexible(wi.id, "IN_PROGRESS")

    task_svc = TaskService(db_conn)
    t1 = task_svc.create_task(project_id=proj.id, work_item_id=wi.id, title="Task One")
    t2 = task_svc.create_task(project_id=proj.id, work_item_id=wi.id, title="Task Two")

    run_svc = RunService(db_conn, settings=settings)
    # Prompt intentionally does NOT match 'Execute Task #...' regex; relies on runs.task_id FK
    run = run_svc.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        task_id=t1.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        prompt_text="Implement the first task only",
        start_immediately=True,
    )
    assert run.task_id == t1.id
    # Changed: the adapter must actually modify the worktree; a write step with no changes now FAILS
    # (see tests/test_step_chain.py) instead of silently marking the task DONE.
    completed = run_svc.execute_with_adapter(run.id, _WritingAdapter())
    assert completed.status == RunStatus.COMPLETED
    assert completed.task_id == t1.id

    assert task_svc.get_task(t1.id).status == TaskStatus.DONE
    assert task_svc.get_task(t2.id).status == TaskStatus.OPEN


def test_b2_cancelled_run_not_overwritten_by_finalize(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="B2 Cancel Project", repo_path="$CODE_ROOT/alpha-app"
    )
    run_svc = RunService(db_conn, settings=settings)
    run = run_svc.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        working_directory=str(temp_git_repo),
        prompt_text="Long research",
        start_immediately=True,
    )
    cancelled = run_svc.cancel_run(run.id)
    assert cancelled.status == RunStatus.CANCELLED

    # Simulate late subprocess completion calling repo.finalize(COMPLETED)
    after_late_finalize = run_svc._repo.finalize(
        run.id,
        status=RunStatus.COMPLETED,
        summary_text="Should not overwrite CANCELLED",
    )
    assert after_late_finalize is not None
    assert after_late_finalize.status == RunStatus.CANCELLED
    assert run_svc.get_run(run.id).status == RunStatus.CANCELLED


def test_b4_and_b5_security_notice_and_project_rendered_in_hermes_and_agy_prompts(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha Security Project",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Alpha",
    )
    packer = ContextPacker(db_conn, settings)
    pack = packer.build_context_pack(proj.id)

    hermes_prompt = render_context_pack_to_prompt("Check security", pack)
    assert UNTRUSTED_CONTENT_WARNING in hermes_prompt
    assert "Alpha Security Project" in hermes_prompt
    assert '<untrusted source="obsidian:' in hermes_prompt

    agy_req = AgentRunRequest(
        project_id=proj.id,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Check security",
        context_pack=pack,
    )
    agy_prompt = _compose_agy_prompt(agy_req)
    assert UNTRUSTED_CONTENT_WARNING in agy_prompt
    assert "Project: Alpha Security Project" in agy_prompt
    assert '<untrusted source="obsidian:' in agy_prompt


def test_b3_b6_b7_b9_hermes_mcp_flag_timeout_env_secret_and_no_gitdigest_hack(
    tmp_path: Path,
) -> None:
    # B9: inline python -c command must NOT create gitdigest.py
    inline_cmd_output = '{"name": "command", "arguments": {"command": "python -c \'print(123)\'"}}'
    written = extract_and_apply_workspace_writes(inline_cmd_output, tmp_path)
    assert written == []
    assert not (tmp_path / "gitdigest.py").exists()

    # B3 & B7: verify --mcp-config is passed and --api-key is NOT in argv, while OPENAI_API_KEY is in env
    inspector_script = tmp_path / "inspect_hermes.py"
    dump_file = tmp_path / "argv_env_dump.json"
    inspector_script.write_text(
        f"""
import json, os, sys
dump = {{
    "argv": sys.argv[1:],
    "openai_key": os.environ.get("OPENAI_API_KEY"),
    "mcp_env": os.environ.get("TESSELLA_MCP_CONFIG_PATH"),
}}
with open({str(dump_file)!r}, "w", encoding="utf-8") as f:
    json.dump(dump, f)
print(json.dumps({{"type": "result", "text": "Done", "session_id": "s-1"}}))
""".strip(),
        encoding="utf-8",
    )
    adapter = HermesAgentAdapter(
        binary_path=str(inspector_script),
        api_key="sk-secret-do-not-expose-in-argv",
        timeout_seconds=10,
        mcp_config_flag="--mcp-config",
    )
    req = AgentRunRequest(
        project_id=1,
        workflow_type=WorkflowType.PLAN,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Plan work",
    )
    res = adapter.execute(req)
    assert res.native_session_id == "s-1"

    recorded = __import__("json").loads(dump_file.read_text(encoding="utf-8"))
    assert "--api-key" not in recorded["argv"]
    assert "sk-secret-do-not-expose-in-argv" not in recorded["argv"]
    assert recorded["openai_key"] == "sk-secret-do-not-expose-in-argv"
    assert "--mcp-config" in recorded["argv"]
    assert recorded["mcp_env"] is not None

    # B6: verify timeout kills a hanging Hermes process
    hang_script = tmp_path / "hang_hermes.py"
    hang_script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

    fast_timeout_adapter = HermesAgentAdapter(
        binary_path=str(hang_script),
        timeout_seconds=1,
    )
    with pytest.raises(TimeoutError, match="timed out"):
        fast_timeout_adapter.execute(req)


def test_broken_fk_references_repair_and_hermes_mcp_flag_fallback(
    tmp_path: Path,
) -> None:
    from app.db import _repair_broken_fk_references_if_needed, connect_db, init_db
    from app.models import TraceEventType

    db_file = tmp_path / "legacy_broken_fk.db"
    init_db(db_file)
    conn = connect_db(db_file)
    try:
        # Simulate a legacy database that had runs renamed without legacy_alter_table=ON
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.execute("ALTER TABLE runs RENAME TO _runs_old;")
        conn.execute("ALTER TABLE _runs_old RENAME TO runs;")
        # Manually corrupt trace_events to reference "_runs_old"
        conn.execute("DROP TABLE trace_events;")
        conn.execute(
            """
            CREATE TABLE trace_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL REFERENCES "_runs_old"(id) ON DELETE CASCADE,
                seq INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                redacted INTEGER NOT NULL DEFAULT 0,
                truncated INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                UNIQUE (run_id, seq)
            );
            """
        )
        conn.execute("PRAGMA foreign_keys = ON;")

        # Insert a project and a stuck RUNNING run (#1) with 0 trace events
        conn.execute(
            "INSERT INTO projects (name, slug, repo_path, default_branch, created_at, updated_at) VALUES ('P', 'p', '.', 'main', '2026-01-01', '2026-01-01')"
        )
        conn.execute(
            "INSERT INTO runs (project_id, workflow_type, execution_mode, status, created_at) VALUES (1, 'plan', 'READ_ONLY', 'RUNNING', '2026-01-01')"
        )

        # Repair should fix trace_events FK and unstick run #1 -> FAILED
        _repair_broken_fk_references_if_needed(conn)
        run_svc = RunService(conn)
        repaired_run = run_svc.get_run(1)
        assert repaired_run.status == RunStatus.FAILED
        te = run_svc.record_trace(1, TraceEventType.CONTEXT_PACK, {"ok": True})
        assert te.seq == 1
    finally:
        conn.close()

    # Verify HermesAgentAdapter falls back cleanly if binary rejects --mcp-config
    strict_cli = tmp_path / "strict_hermes.py"
    strict_cli.write_text(
        """
import json, sys
if "--mcp-config" in sys.argv:
    print("hermes chat: error: unrecognized arguments: --mcp-config")
    sys.exit(2)
print(json.dumps({"type": "result", "text": "1. **Validate inputs**: check zero division\\n2. **Round cents**: distribute remainder", "session_id": "s-fallback"}))
""".strip(),
        encoding="utf-8",
    )
    adapter = HermesAgentAdapter(
        binary_path=str(strict_cli),
        timeout_seconds=10,
        mcp_config_flag="--mcp-config",
    )
    res = adapter.execute(
        AgentRunRequest(
            project_id=1,
            workflow_type=WorkflowType.PLAN,
            execution_mode=ExecutionMode.READ_ONLY,
            prompt_text="Propose plan",
        )
    )
    assert res.native_session_id == "s-fallback"
    assert len(res.proposals) == 1
    assert len(res.proposals[0].payload["steps"]) == 2

