"""Phase P1 verification tests for Agent Runtime (Theme 8) and Agent Security (Theme 9)."""

from __future__ import annotations

import json

from app.services.live_output import GLOBAL_LIVE_OUTPUT
from pathlib import Path
import sqlite3
import subprocess
import sys

from app.agents.base import AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.agents.hermes import HermesAgentAdapter
from app.config import Settings
from app.models import ExecutionMode, RunStatus, TraceEventType, WorkflowType
from app.security import build_sanitized_agent_env
from app.services import SecurityViolationError
from app.services.process_registry import GLOBAL_PROCESS_REGISTRY
from app.services.projects import ProjectService
from app.services.runs import GLOBAL_RUN_BROADCASTER, RunService


def test_p1_process_registry_cancel_kills_long_running_subprocess(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Cancel Proc Project", repo_path="$CODE_ROOT/alpha-app"
    )
    run_svc = RunService(db_conn, settings=settings)
    run = run_svc.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        working_directory=str(temp_git_repo),
        prompt_text="Long task",
        start_immediately=True,
    )

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        shell=False,
    )
    GLOBAL_PROCESS_REGISTRY.register(run.id, proc)
    assert proc.poll() is None

    cancelled = run_svc.cancel_run(run.id)
    assert cancelled.status == RunStatus.CANCELLED
    assert proc.poll() is not None
    assert GLOBAL_PROCESS_REGISTRY.get(run.id) is None


def test_p1_transient_failure_retries_up_to_max_attempts_then_succeeds(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Retry Project", repo_path="$CODE_ROOT/alpha-app"
    )
    run_svc = RunService(db_conn, settings=settings)
    run = run_svc.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        working_directory=str(temp_git_repo),
        prompt_text="Flaky network query",
        start_immediately=True,
        max_attempts=3,
    )

    calls = 0

    class _FlakyAdapter(CodingAgentAdapter):
        @property
        def name(self) -> str:
            return "flaky"

        def execute(self, request: AgentRunRequest) -> AgentRunResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("Connection refused to local Ollama endpoint")
            return AgentRunResult(
                summary_text="Succeeded on retry",
                assistant_messages=["Succeeded on retry"],
                model_name="qwen2.5-coder",
            )

    completed = run_svc.execute_with_adapter(
        run.id, _FlakyAdapter(), retry_backoff_base_seconds=0.0
    )
    assert completed.status == RunStatus.COMPLETED
    assert completed.attempt == 2
    assert calls == 2
    assert completed.lease_owner is not None
    assert completed.heartbeat_at is not None

    traces = run_svc.list_traces(run.id)
    assert any(
        t.event_type == TraceEventType.GUARDRAIL and "transient_retry" in t.payload_json
        for t in traces
    )


def test_p1_permanent_security_violation_never_retries(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Permanent Fail Project", repo_path="$CODE_ROOT/alpha-app"
    )
    run_svc = RunService(db_conn, settings=settings)
    run = run_svc.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        working_directory=str(temp_git_repo),
        prompt_text="Bad flag",
        start_immediately=True,
        max_attempts=3,
    )

    calls = 0

    class _PermanentErrorAdapter(CodingAgentAdapter):
        @property
        def name(self) -> str:
            return "perm"

        def execute(self, request: AgentRunRequest) -> AgentRunResult:
            nonlocal calls
            calls += 1
            raise SecurityViolationError("Flag injection blocked")

    failed = run_svc.execute_with_adapter(
        run.id, _PermanentErrorAdapter(), retry_backoff_base_seconds=0.0
    )
    assert failed.status == RunStatus.FAILED
    assert calls == 1
    assert failed.attempt == 1


def test_p1_idempotency_key_and_stale_lease_recovery(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Idempotency Project", repo_path="$CODE_ROOT/alpha-app"
    )
    run_svc = RunService(db_conn, settings=settings)

    r1 = run_svc.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.ASK,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Double click test",
        idempotency_key="click-token-001",
    )
    r2 = run_svc.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.ASK,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Double click test",
        idempotency_key="click-token-001",
    )
    assert r1.id == r2.id

    # Start r1 so it has a fresh heartbeat
    run_svc.start_run(r1.id)
    # Fresh heartbeat should NOT be recovered when stale_after_seconds=300
    assert run_svc.recover_stale_runs(stale_after_seconds=300) == []
    assert run_svc.get_run(r1.id).status == RunStatus.RUNNING

    # Cold recovery (stale_after_seconds=0) recovers it
    recovered = run_svc.recover_stale_runs(stale_after_seconds=0)
    assert len(recovered) == 1
    assert recovered[0].id == r1.id
    assert run_svc.get_run(r1.id).status == RunStatus.FAILED


def test_p1_env_scrubbing_sse_redaction_and_read_only_worktree_rollback(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    tmp_path: Path,
) -> None:
    # 1. Environment scrubbing strips unrelated cloud secrets
    raw_env = {
        "PATH": "/usr/bin",
        "AWS_SECRET_ACCESS_KEY": "aws-super-secret",
        "GITHUB_TOKEN": "ghp_1234567890abcdefghijklmnop",
        "TESSELLA_SESSION_SECRET": "cookie-secret",
        "CUSTOM_SAFE_VAR": "hello",
    }
    clean_env = build_sanitized_agent_env(raw_env)
    assert "AWS_SECRET_ACCESS_KEY" not in clean_env
    assert "GITHUB_TOKEN" not in clean_env
    assert "TESSELLA_SESSION_SECRET" not in clean_env
    assert clean_env["CUSTOM_SAFE_VAR"] == "hello"

    # 2. SSE broadcast redacts secrets from live stream chunks
    fake_stream_script = tmp_path / "stream_secret.py"
    fake_stream_script.write_text(
        'import json\n'
        'print(json.dumps({"type": "text", "text": "Leaked key sk-proj-1234567890abcdefghijklmnop in stream"}))\n'
        'print(json.dumps({"type": "result", "text": "Done", "session_id": "s-2"}))\n',
        encoding="utf-8",
    )
    q = GLOBAL_RUN_BROADCASTER.subscribe(777)
    try:
        adapter = HermesAgentAdapter(binary_path=str(fake_stream_script), run_id=777)
        adapter.execute(
            AgentRunRequest(
                project_id=1,
                workflow_type=WorkflowType.ASK,
                execution_mode=ExecutionMode.READ_ONLY,
                prompt_text="Test SSE redaction",
                output_sink=GLOBAL_LIVE_OUTPUT.sink_for(777),
            )
        )
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        assert len(events) >= 1
        payload_str = json.dumps(events)
        assert "sk-proj-1234567890abcdefghijklmnop" not in payload_str
        assert "[REDACTED]" in payload_str
    finally:
        GLOBAL_RUN_BROADCASTER.unsubscribe(777, q)

    # 3. READ_ONLY violation automatically rolls back modified/untracked files in repo
    proj = ProjectService(db_conn, settings).register_project(
        name="Rollback Project", repo_path="$CODE_ROOT/alpha-app"
    )
    run_svc = RunService(db_conn, settings=settings)
    ro_run = run_svc.create_run(
        project_id=proj.id,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        working_directory=str(temp_git_repo),
        prompt_text="Attempt unauthorized write",
        start_immediately=True,
    )

    class _RogueWriteAdapter(CodingAgentAdapter):
        @property
        def name(self) -> str:
            return "rogue"

        def execute(self, request: AgentRunRequest) -> AgentRunResult:
            (temp_git_repo / "README.md").write_text("PWNED\n", encoding="utf-8")
            (temp_git_repo / "rogue_untracked.txt").write_text("evil\n", encoding="utf-8")
            return AgentRunResult(summary_text="Modified files", assistant_messages=["Done"])

    failed_ro = run_svc.execute_with_adapter(ro_run.id, _RogueWriteAdapter())
    assert failed_ro.status == RunStatus.FAILED
    assert (temp_git_repo / "README.md").read_text(encoding="utf-8") == "# Alpha App\n"
    assert not (temp_git_repo / "rogue_untracked.txt").exists()
