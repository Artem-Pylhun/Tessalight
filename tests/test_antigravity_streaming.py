"""Antigravity adapter streams stdout lines, registers the process, and honors timeouts."""

from __future__ import annotations

import json
from pathlib import Path
import textwrap

import pytest

from app.agents.antigravity import AntigravityAgentAdapter
from app.agents.base import AgentRunRequest
from app.models import ExecutionMode, WorkflowType
from app.services.process_registry import GLOBAL_PROCESS_REGISTRY

OK_SCRIPT = textwrap.dedent(
    """
    import json, sys, time
    print("line one", flush=True)
    print("token sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789", flush=True)
    print(json.dumps({"result": "all done", "session_id": "conv-1"}), flush=True)
    """
)
SLOW_SCRIPT = "import time\nprint('start', flush=True)\ntime.sleep(60)\n"


def _request(sink) -> AgentRunRequest:
    return AgentRunRequest(
        project_id=1,
        workflow_type=WorkflowType.RESTORE_CONTEXT
        if hasattr(WorkflowType, "RESTORE_CONTEXT")
        else list(WorkflowType)[0],
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="hi",
        output_sink=sink,
    )


def _script(tmp_path: Path, body: str) -> str:
    path = tmp_path / "fake_agy.py"
    path.write_text(body, encoding="utf-8")
    return str(path)


def test_streams_lines_and_registers_process(tmp_path: Path) -> None:
    chunks: list[str] = []
    seen_registered: list[bool] = []

    def sink(text: str, kind: str = "text") -> None:
        seen_registered.append(GLOBAL_PROCESS_REGISTRY.get(4242) is not None)
        chunks.append(text)

    adapter = AntigravityAgentAdapter(binary_path=_script(tmp_path, OK_SCRIPT), run_id=4242)
    result = adapter.execute(_request(sink))

    assert len(chunks) == 3
    assert chunks[0].strip() == "line one"
    assert all(seen_registered)
    assert GLOBAL_PROCESS_REGISTRY.get(4242) is None
    assert result.summary_text == "all done"
    assert result.native_session_id == "conv-1"


def test_timeout_kills_and_unregisters(tmp_path: Path) -> None:
    adapter = AntigravityAgentAdapter(binary_path=_script(tmp_path, SLOW_SCRIPT), run_id=4243)
    adapter._timeout = 1  # bypass the 30s floor for a fast test
    with pytest.raises(TimeoutError):
        adapter.execute(_request(None))
    assert GLOBAL_PROCESS_REGISTRY.get(4243) is None


def test_nonzero_exit_raises(tmp_path: Path) -> None:
    adapter = AntigravityAgentAdapter(
        binary_path=_script(tmp_path, "import sys\nprint('boom', file=sys.stderr)\nsys.exit(3)\n"),
        run_id=4244,
    )
    with pytest.raises(RuntimeError, match="boom"):
        adapter.execute(_request(None))
    assert GLOBAL_PROCESS_REGISTRY.get(4244) is None


def test_missing_binary_raises_runtime_error(tmp_path: Path) -> None:
    adapter = AntigravityAgentAdapter(binary_path=str(tmp_path / "nope-agy"), run_id=4245)
    with pytest.raises(RuntimeError, match="could not be launched"):
        adapter.execute(_request(None))
