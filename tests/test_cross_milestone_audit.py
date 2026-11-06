"""Cross-milestone M1–M5 integration, adapter wiring, and adversarial audit tests."""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import sys

from fastapi.testclient import TestClient
import pytest

from app.agents.base import AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.config import Settings
from app.main import create_app
from app.models import ApprovalStatus, ProposalType, RunStatus
from app.services import SecurityViolationError, ValidationError
from app.services.approvals import ApprovalService
from app.services.handoffs import HandoffService
from app.services.obsidian_writer import ObsidianVaultWriter
from app.services.projects import ProjectService
from app.services.runs import RunService


class _SynthesisAdapter(CodingAgentAdapter):
    @property
    def name(self) -> str:
        return "synth-mock"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        return AgentRunResult(
            summary_text="Synthesized handoff note (token sk-proj-1234567890abcdefghijklmnop)",
            assistant_messages=["Reviewed ahead commits and open tasks."],
            prompt_tokens=90,
            completion_tokens=30,
        )


def test_approval_human_edit_revalidates_and_redacts_secrets_before_vault_write(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_obsidian_vault: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Audit Edit Proj",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Alpha",
    )
    approvals = ApprovalService(db_conn, vault_root=temp_obsidian_vault)

    ap = approvals.propose(
        project_id=proj.id,
        proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
        payload={
            "rel_path": "Projects/Alpha/HumanRedacted.md",
            "content": "# Initial Safe Draft\n",
            "expected_sha256": "",
        },
    )

    # 1. Whitespace-only edited_content is rejected and rolls back cleanly
    with pytest.raises(ValidationError, match="non-empty 'content'"):
        approvals.approve(ap.id, edited_content="   \n  ")

    still_pending = approvals.get_approval(ap.id)
    assert still_pending.status == ApprovalStatus.PENDING
    assert still_pending.executed_at is None
    assert not (temp_obsidian_vault / "Projects/Alpha/HumanRedacted.md").exists()

    # 2. Accidental secret in human edited_content is scrubbed before hitting disk or SQLite notes
    leaked_secret = "sk-live-9876543210abcdefghijklmnop"
    approved = approvals.approve(
        ap.id,
        edited_content=f"# Final Note\n accidental key: {leaked_secret}\n",
    )
    assert approved.status == ApprovalStatus.APPROVED

    disk_text = (temp_obsidian_vault / "Projects/Alpha/HumanRedacted.md").read_text(encoding="utf-8")
    assert leaked_secret not in disk_text
    assert "[REDACTED]" in disk_text

    note_row = db_conn.execute(
        "SELECT content FROM notes WHERE source_approval_id = ?", (ap.id,)
    ).fetchone()
    assert note_row is not None
    assert leaked_secret not in note_row["content"]


def test_obsidian_writer_blocks_intra_vault_symlink_to_protected_dir(
    temp_obsidian_vault: Path,
) -> None:
    writer = ObsidianVaultWriter(temp_obsidian_vault)
    intra_symlink = temp_obsidian_vault / "Projects" / "Alpha" / "ProtectedLink"
    try:
        os.symlink(
            temp_obsidian_vault / ".obsidian",
            intra_symlink,
            target_is_directory=True,
        )
    except OSError:
        pytest.skip("Filesystem/OS privilege does not allow creating test symlink.")

    with pytest.raises(SecurityViolationError):
        writer.write_note("Projects/Alpha/ProtectedLink/evil.md", "# Intra-vault escape")


def test_handoff_marks_run_failed_on_exception_and_supports_adapter_synthesis(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
) -> None:
    tight_settings = replace(settings, trace_payload_max_bytes=512)
    proj = ProjectService(db_conn, tight_settings).register_project(
        name="Audit Handoff",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path="Projects/Alpha",
    )

    # 1. Oversized handoff proposal raises ValidationError and marks run FAILED (not stranded RUNNING)
    handoff_tight = HandoffService(db_conn, tight_settings)
    with pytest.raises(ValidationError):
        handoff_tight.create_handoff(
            project_id=proj.id,
            custom_notes="X" * 2000,
        )

    runs = RunService(db_conn, settings=tight_settings).list_runs(proj.id)
    assert len(runs) == 1
    assert runs[0].status == RunStatus.FAILED

    # 2. Optional READ_ONLY adapter synthesis appends redacted synthesis and records tokens
    normal_handoff = HandoffService(db_conn, settings)
    res = normal_handoff.create_handoff(
        project_id=proj.id,
        adapter=_SynthesisAdapter(),
    )
    assert "## Agent Synthesis" in res.note_content
    assert "sk-proj-" not in res.note_content
    assert "[REDACTED]" in res.note_content
    synth_run = RunService(db_conn, settings=settings).get_run(res.run_id)
    assert synth_run.status == RunStatus.COMPLETED
    assert synth_run.prompt_tokens == 90
    assert synth_run.completion_tokens == 30


def test_ui_continue_and_answer_routes_preserve_hermes_session_across_turns(
    settings: Settings,
    temp_git_repo: Path,
    temp_obsidian_vault: Path,
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "hermes_turn_state.json"
    fake_cli = tmp_path / "fake_hermes_turns.py"
    fake_cli.write_text(
        f"""
import json, sys
from pathlib import Path

args = sys.argv[1:]
session_arg = None
if "--resume" in args:
    session_arg = args[args.index("--resume") + 1]
elif "--session" in args:
    session_arg = args[args.index("--session") + 1]

state_path = Path({str(state_file)!r})
calls = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else []
calls.append({{"args": args, "session": session_arg}})
state_path.write_text(json.dumps(calls), encoding="utf-8")

if len(calls) == 1:
    print(json.dumps({{
        "summary": "Need answer before coding",
        "messages": ["Asking clarifying question"],
        "native_session_id": "hermes-ui-session-777",
        "questions": ["Should we validate input strictly?"],
    }}))
else:
    print(json.dumps({{
        "summary": "Resumed Hermes coding turn completed",
        "messages": ["Implemented strict validation"],
        "native_session_id": session_arg or "missing-session",
    }}))
""".strip(),
        encoding="utf-8",
    )

    if sys.platform == "win32":
        launcher = tmp_path / "fake_hermes_turns.cmd"
        launcher.write_text(f'@"{sys.executable}" "{fake_cli}" %*\n', encoding="utf-8")
    else:
        launcher = tmp_path / "fake_hermes_turns.sh"
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{fake_cli}" "$@"\n',
            encoding="utf-8",
        )
        launcher.chmod(0o755)

    hermes_settings = replace(settings, hermes_bin=str(launcher))
    app = create_app(hermes_settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{hermes_settings.port}")
    client.get("/")
    headers = {
        "Origin": f"http://127.0.0.1:{hermes_settings.port}",
        "Accept": "application/json",
    }

    # Register project with preferred_adapter="hermes"
    p_resp = client.post(
        "/projects",
        json={
            "name": "Hermes UI Loop",
            "repo_path": "$CODE_ROOT/alpha-app",
            "preferred_adapter": "hermes",
            "default_branch": "main",
            "focus": True,
        },
        headers=headers,
    )
    assert p_resp.status_code == 201
    proj_id = p_resp.json()["id"]

    wi_resp = client.post(
        "/work-items",
        json={"project_id": proj_id, "title": "Wire UI session resume", "kind": "feature"},
        headers=headers,
    )
    assert wi_resp.status_code == 201
    wi_id = wi_resp.json()["id"]

    # Turn 1 via POST /work-items/{id}/continue uses preferred_adapter="hermes" and creates CODING session
    cont_resp = client.post(
        f"/work-items/{wi_id}/continue",
        json={"prompt_text": "Implement validation"},
        headers=headers,
    )
    assert cont_resp.status_code == 201
    r1_data = cont_resp.json()
    assert r1_data["adapter_name"] == "hermes"
    assert r1_data["session_id"] is not None
    assert r1_data["status"] == "PAUSED_ON_USER"

    # Turn 2 via POST /runs/{id}/answer resumes Hermes with --session hermes-ui-session-777
    ans_resp = client.post(
        f"/runs/{r1_data['id']}/answer",
        json={"answer": "Yes, enforce strict validation."},
        headers=headers,
    )
    assert ans_resp.status_code == 200
    r2_data = ans_resp.json()
    assert r2_data["adapter_name"] == "hermes"
    assert r2_data["session_id"] == r1_data["session_id"]
    assert r2_data["status"] == "COMPLETED"
    assert "Resumed Hermes coding turn completed" in r2_data["summary_text"]

    calls = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(calls) == 2
    assert calls[0]["session"] is None
    assert calls[1]["session"] == "hermes-ui-session-777"


def test_htmx_lite_supports_hx_get_and_polling_without_cdns() -> None:
    js_path = Path(__file__).resolve().parent.parent / "app" / "ui" / "static" / "htmx-lite.js"
    js_text = js_path.read_text(encoding="utf-8")
    assert "[hx-get]" in js_text
    assert 'hx-trigger^="every "' in js_text
    assert "http://" not in js_text
    assert "https://" not in js_text
