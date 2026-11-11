"""Stage 9 tests for HermesAgentAdapter: flag rejection, safe subprocess execution, and parsing."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from app.agents import AgentRunRequest
from app.agents.hermes import HermesAgentAdapter, parse_hermes_output, validate_safe_identifier
from app.models import ExecutionMode, ProposalType, WorkflowType
from app.services import SecurityViolationError


def test_flag_injection_rejection() -> None:
    malicious_identifiers = [
        "-o",
        "--output=/evil",
        "--config=pwned.json",
        "-r",
        "---bad",
    ]
    for bad_id in malicious_identifiers:
        with pytest.raises(SecurityViolationError, match="must not begin with '-'"):
            validate_safe_identifier(bad_id, "test_field")

    # Control chars / null bytes also rejected
    with pytest.raises(SecurityViolationError, match="Control character"):
        validate_safe_identifier("session\x00inject", "test_field")
    with pytest.raises(SecurityViolationError, match="Control character"):
        validate_safe_identifier("session\ninject", "test_field")

    # Safe identifiers allowed
    assert validate_safe_identifier("hermes-12345") == "hermes-12345"
    assert validate_safe_identifier("model_v2.0") == "model_v2.0"
    assert validate_safe_identifier(None) == ""


def test_parse_hermes_json_payload() -> None:
    raw_payload = json.dumps(
        {
            "summary": "Completed research on repository context.",
            "messages": ["Examined main.py", "Found 3 endpoints"],
            "native_session_id": "hermes-session-abc",
            "questions": ["Should we enable caching?"],
            "proposals": [
                {
                    "proposal_type": "create_task",
                    "payload": {"title": "Add caching layer", "description": "Redis cache"},
                }
            ],
            "prompt_tokens": 1500,
            "completion_tokens": 250,
            "model_name": "qwen2.5-coder",
        }
    )
    result = parse_hermes_output(raw_payload)
    assert result.summary_text == "Completed research on repository context."
    assert len(result.assistant_messages) == 2
    assert result.native_session_id == "hermes-session-abc"
    assert result.questions == ["Should we enable caching?"]
    assert len(result.proposals) == 1
    assert result.proposals[0].proposal_type == ProposalType.CREATE_TASK
    assert result.proposals[0].payload["title"] == "Add caching layer"
    assert result.prompt_tokens == 1500
    assert result.completion_tokens == 250
    assert result.model_name == "qwen2.5-coder"


def test_parse_hermes_line_delimited_output() -> None:
    raw_lines = "\n".join(
        [
            "Analyzing project structure...",
            '{"event": "assistant_text", "text": "Project uses FastAPI."}',
            '{"event": "question", "question": "What database should we use?"}',
            '{"event": "proposal", "proposal_type": "propose_plan", "payload": {"title": "DB plan", "steps": ["create tables"]}}',
            "prompt_tokens=420 completion_tokens=85",
            "session_id: hermes-sess-999",
            "Summary: Successfully parsed requirements.",
        ]
    )
    result = parse_hermes_output(raw_lines)
    assert result.prompt_tokens == 420
    assert result.completion_tokens == 85
    assert result.native_session_id == "hermes-sess-999"
    assert result.questions == ["What database should we use?"]
    assert len(result.proposals) == 1
    assert result.proposals[0].proposal_type == ProposalType.PROPOSE_PLAN


def test_hermes_adapter_execution_with_fake_cli(tmp_path: Path) -> None:
    # Create deterministic fake Hermes CLI script
    fake_cli = tmp_path / "fake_hermes.py"
    fake_cli.write_text(
        r'''
import sys, json, os

args = sys.argv[1:]
# Verify prompt is present
assert "chat" in args
assert "-q" in args

# Output structured response
out = {
    "summary": "Fake Hermes finished research.",
    "messages": ["Step 1 done", "Step 2 done"],
    "native_session_id": "sess-fake-001",
    "prompt_tokens": 100,
    "completion_tokens": 50,
    "questions": ["Is this sufficient?"],
    "proposals": [
        {
            "proposal_type": "create_task",
            "payload": {"title": "Followup task"}
        }
    ]
}
print(json.dumps(out))
sys.exit(0)
'''.strip(),
        encoding="utf-8",
    )

    vault_dir = tmp_path / "vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    db_file = tmp_path / "test.db"
    db_file.write_text("", encoding="utf-8")

    adapter = HermesAgentAdapter(
        binary_path=sys.executable,
        model_name="fake-model",
        vault_root=vault_dir,
        db_path=db_file,
    )
    # Re-route invocation through the fake script
    adapter._binary_path = f"{sys.executable} {fake_cli}"  # We will test dedicated binary list below

    # Now let's test using adapter with a wrapper script as binary
    if sys.platform == "win32":
        launcher = tmp_path / "fake_hermes.cmd"
        launcher.write_text(f'@"{sys.executable}" "{fake_cli}" %*\n', encoding="utf-8")
        adapter_under_test = HermesAgentAdapter(
            binary_path=str(launcher),
            model_name="test-model",
            vault_root=vault_dir,
            db_path=db_file,
        )
    else:
        launcher = tmp_path / "fake_hermes.sh"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_cli}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
        adapter_under_test = HermesAgentAdapter(
            binary_path=str(launcher),
            model_name="test-model",
            vault_root=vault_dir,
            db_path=db_file,
        )

    req = AgentRunRequest(
        project_id=1,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Inspect current architecture.",
    )
    res = adapter_under_test.execute(req)
    assert res.summary_text == "Fake Hermes finished research."
    assert res.native_session_id == "sess-fake-001"
    assert res.prompt_tokens == 100
    assert res.completion_tokens == 50
    assert res.questions == ["Is this sufficient?"]
    assert len(res.proposals) == 1
    assert res.proposals[0].payload["title"] == "Followup task"


def test_hermes_adapter_rejects_flag_injection_at_execution_time(tmp_path: Path) -> None:
    adapter = HermesAgentAdapter(binary_path=sys.executable)
    req = AgentRunRequest(
        project_id=1,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="hello",
        native_session_id="--malicious-flag",
    )
    with pytest.raises(SecurityViolationError, match="must not begin with '-'"):
        adapter.execute(req)


def test_hermes_adapter_records_error_on_cli_failure(tmp_path: Path) -> None:
    failing_cli = tmp_path / "failing_hermes.py"
    failing_cli.write_text(
        "import sys\nprint('Fatal runtime error: out of memory', file=sys.stderr)\nsys.exit(2)\n",
        encoding="utf-8",
    )

    if sys.platform == "win32":
        launcher = tmp_path / "failing.cmd"
        launcher.write_text(f'@"{sys.executable}" "{failing_cli}" %*\n', encoding="utf-8")
    else:
        launcher = tmp_path / "failing.sh"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{failing_cli}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)

    adapter = HermesAgentAdapter(binary_path=str(launcher))
    req = AgentRunRequest(
        project_id=1,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Crash test",
    )
    with pytest.raises(RuntimeError, match="Hermes execution failed"):
        adapter.execute(req)


def test_parse_hermes_tool_call_with_windows_paths_and_fenced_json(tmp_path: Path) -> None:
    from app.agents.hermes import extract_and_apply_workspace_writes

    raw_output = r"""```json
{
  "name": "write_file",
  "arguments": {
    "path": "F:\Code\GitDigest\docs\start_application.md",
    "content": "# How to Start the GitDigest Application\n\n## Prerequisites\n\n- Python 3.8+\n"
  }
}
```"""
    result = parse_hermes_output(raw_output)
    assert len(result.assistant_messages) == 1
    assert "start_application.md" in result.assistant_messages[0]
    assert "How to Start the GitDigest Application" in result.assistant_messages[0]

    # Test file writing to target directory
    repo_dir = tmp_path / "GitDigest"
    repo_dir.mkdir(parents=True)
    written = extract_and_apply_workspace_writes(raw_output, repo_dir)
    assert len(written) == 1
    created_file = repo_dir / "docs" / "start_application.md"
    assert created_file.exists()
    assert "# How to Start the GitDigest Application" in created_file.read_text(encoding="utf-8")


def test_parse_hermes_tool_call_propose_plan() -> None:
    raw_output = r"""```json
{
  "name": "propose_plan",
  "arguments": {
    "work_item_id": "#6",
    "description": "I need you to write document about how to start the application.",
    "steps": [
      {
        "step": "Identify the necessary components for starting the application.",
        "details": "Review the codebase and identify the critical components and dependencies."
      },
      {
        "step": "Create a directory for the documentation.",
        "details": "Ensure there is a designated folder within the repository."
      }
    ]
  }
}
```"""
    result = parse_hermes_output(raw_output)
    assert len(result.proposals) == 1
    prop = result.proposals[0]
    assert prop.proposal_type == ProposalType.PROPOSE_PLAN
    assert prop.payload["title"] == "I need you to write document about how to start the application."
    assert len(prop.payload["steps"]) == 2
    assert prop.payload["steps"][0]["title"] == "Identify the necessary components for starting the application."
    assert len(result.assistant_messages) == 1
    assert "Proposed Plan" in result.assistant_messages[0]
    assert "Identify the necessary components" in result.assistant_messages[0]


def test_parse_hermes_tool_call_propose_plan_with_step_id_and_actions() -> None:
    raw_output = r"""{
  "name": "propose_plan",
  "arguments": {
    "work_item_id": 6,
    "description": "Write document about how to start the application.",
    "steps": [
      {
        "step_id": 1,
        "description": "Identify the prerequisites for running the application.",
        "actions": [
          "Review the README file for any prerequisites.",
          "Identify any external dependencies or software required."
        ]
      },
      {
        "step_id": 4,
        "description": "Document the steps to clone the repository.",
        "actions": [
          "Add a section titled 'Cloning the Repository'.",
          "Provide the command to clone the repository: 'git clone F:\\Code\\GitDigest'."
        ]
      }
    ]
  }
}"""
    result = parse_hermes_output(raw_output)
    assert len(result.proposals) == 1
    prop = result.proposals[0]
    assert prop.proposal_type == ProposalType.PROPOSE_PLAN
    assert prop.payload["title"] == "Write document about how to start the application."
    assert len(prop.payload["steps"]) == 2
    assert prop.payload["steps"][0]["title"] == "Identify the prerequisites for running the application."
    assert "Review the README" in prop.payload["steps"][0]["description"]
    assert prop.payload["steps"][1]["title"] == "Document the steps to clone the repository."
    assert "git clone" in prop.payload["steps"][1]["description"]
    assert len(result.assistant_messages) == 1
    assert "Proposed Plan" in result.assistant_messages[0]


def test_hermes_adapter_retries_without_resume_on_code_2(tmp_path: Path) -> None:
    fake_cli = tmp_path / "fake_hermes_resume_fail.py"
    fake_cli.write_text(
        r'''
import sys, json

args = sys.argv[1:]
if "--resume" in args:
    err_json = {
        "type": "result",
        "exit_code": 2,
        "text": "",
        "error": "Resume retains gateway session policy; creation overrides are unsupported on resume."
    }
    print(json.dumps(err_json))
    sys.exit(2)

out = {
    "summary": "Clean retry turn completed.",
    "messages": ["Turn finished after fresh launch."],
    "native_session_id": "fresh-sess-101",
    "prompt_tokens": 80,
    "completion_tokens": 40,
    "proposals": []
}
print(json.dumps(out))
sys.exit(0)
'''.strip(),
        encoding="utf-8",
    )

    if sys.platform == "win32":
        launcher = tmp_path / "fake_hermes_resume.cmd"
        launcher.write_text(f'@"{sys.executable}" "{fake_cli}" %*\n', encoding="utf-8")
        adapter = HermesAgentAdapter(
            binary_path=str(launcher),
            model_name="new-model",
        )
    else:
        launcher = tmp_path / "fake_hermes_resume.sh"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_cli}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
        adapter = HermesAgentAdapter(
            binary_path=str(launcher),
            model_name="new-model",
        )

    req = AgentRunRequest(
        project_id=1,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        prompt_text="Continue task implementation",
        native_session_id="old-mismatched-session",
    )
    result = adapter.execute(req)
    assert result.summary_text == "Clean retry turn completed."
    assert result.native_session_id == "fresh-sess-101"

