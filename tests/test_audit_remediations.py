"""Adversarial regression tests covering all 7 Milestone M1 audit findings."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.agents import AgentProposal, AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.config import Settings
from app.main import create_app
from app.models import (
    ActorType,
    ExecutionMode,
    ProposalType,
    RunStatus,
    SessionKind,
    TraceEventType,
    WorkflowType,
    WorkItemKind,
    WorkItemStatus,
)
from app.security import redact_secrets, sanitize_payload
from app.services import ConflictError, SecurityViolationError, ValidationError
from app.services.approvals import ApprovalService
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.sessions import SessionService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


class _BadProposalAdapter(CodingAgentAdapter):
    def __init__(self, proposals: list[AgentProposal]) -> None:
        self._proposals = proposals

    @property
    def name(self) -> str:
        return "bad-proposer"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        return AgentRunResult(
            summary_text="Attempted invalid proposal",
            assistant_messages=["Trying proposal"],
            proposals=self._proposals,
        )


def test_finding1_approval_proposals_reject_unchecked_vault_paths(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_obsidian_vault: Path,
    tmp_path: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha", obsidian_path="Projects/Alpha"
    )
    approvals = ApprovalService(db_conn, vault_root=temp_obsidian_vault)

    malicious_paths = [
        ".obsidian/plugins/evil.md",
        ".git/hooks.md",
        ".trash/deleted.md",
        ".hidden.md",
        "Projects/.secret/evil.md",
        "Projects/Alpha/.dotfile.md",
        "C:/Windows/evil.md",
        "C:\\Windows\\System32\\evil.md",
        "/etc/evil.md",
        "\\\\server\\share\\evil.md",
        "../outside.md",
        "Projects/Alpha/../../outside.md",
    ]
    for bad_path in malicious_paths:
        with pytest.raises(SecurityViolationError):
            approvals.propose(
                project_id=proj.id,
                proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
                payload={"rel_path": bad_path, "content": "# Evil"},
            )
        with pytest.raises(SecurityViolationError):
            approvals.propose(
                project_id=proj.id,
                proposal_type=ProposalType.APPEND_OBSIDIAN_NOTE,
                payload={"rel_path": bad_path, "content": "# Evil"},
            )

    # Symlink inside vault pointing outside vault is also rejected on propose()
    outside_md = tmp_path / "outside_target.md"
    outside_md.write_text("# Outside", encoding="utf-8")
    symlink_note = temp_obsidian_vault / "Projects" / "Alpha" / "symlink_out.md"
    try:
        os.symlink(outside_md, symlink_note)
    except OSError:
        pass
    else:
        with pytest.raises(SecurityViolationError):
            approvals.propose(
                project_id=proj.id,
                proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
                payload={"rel_path": "Projects/Alpha/symlink_out.md", "content": "# Escape"},
            )

    # HTTP route POST /approvals also returns 403 Forbidden on protected/absolute vault paths
    client = TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")
    client.get("/")
    resp = client.post(
        "/approvals",
        json={
            "project_id": proj.id,
            "proposal_type": "write_obsidian_note",
            "payload": {"rel_path": ".obsidian/plugins/evil.md", "content": "x"},
        },
        headers={"Origin": f"http://127.0.0.1:{settings.port}"},
    )
    assert resp.status_code == 403


def test_finding2_workspace_write_exclusivity_blocks_path_aliasing(
    db_conn: sqlite3.Connection,
    settings: Settings,
    tmp_path: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha"
    )
    wi1 = WorkItemService(db_conn).create_work_item(project_id=proj.id, title="Item 1")
    wi2 = WorkItemService(db_conn).create_work_item(project_id=proj.id, title="Item 2")

    wt_dir = tmp_path / "WorktreeDir"
    sub_dir = wt_dir / "nested"
    sub_dir.mkdir(parents=True, exist_ok=True)

    runs = RunService(db_conn, vault_root=settings.vault_root)
    r1 = runs.create_run(
        project_id=proj.id,
        work_item_id=wi1.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        working_directory=str(wt_dir),
        start_immediately=True,
    )
    assert r1.status == RunStatus.RUNNING

    alias_variants = [
        f"{wt_dir}/.",
        f"{wt_dir}/",
        f"{wt_dir}/nested/..",
    ]
    if os.name == "nt":
        alias_variants.append(str(wt_dir).upper())
        alias_variants.append(str(wt_dir).lower().replace("\\", "/"))

    for alias_path in alias_variants:
        with pytest.raises(ConflictError):
            runs.create_run(
                project_id=proj.id,
                work_item_id=wi2.id,
                workflow_type=WorkflowType.CONTINUE,
                execution_mode=ExecutionMode.WORKSPACE_WRITE,
                working_directory=alias_path,
                start_immediately=True,
            )


def test_finding3_trace_payload_cap_strict_under_escaped_quotes_and_control_chars() -> None:
    for cap in (512, 16_384):
        for adversarial_text in (
            '"' * (cap * 2),
            "\x01\x02\x03" * (cap * 2),
            '\\"' * (cap * 2),
            "🔒" * cap,
        ):
            out_json, _, truncated = sanitize_payload(
                {"blob": adversarial_text},
                max_bytes=cap,
            )
            assert truncated is True
            encoded_len = len(out_json.encode("utf-8"))
            assert encoded_len <= cap, f"Expected <= {cap} bytes, got {encoded_len}"
            parsed = json.loads(out_json)
            assert parsed["_truncated"] is True


def test_finding4_post_adapter_validation_failure_marks_run_failed_and_unlocks(
    db_conn: sqlite3.Connection,
    settings: Settings,
    tmp_path: Path,
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha"
    )
    wi = WorkItemService(db_conn).create_work_item(project_id=proj.id, title="Fix adapter error")
    wt_dir = tmp_path / "wt-adapter"
    wt_dir.mkdir(parents=True, exist_ok=True)

    runs = RunService(db_conn, vault_root=settings.vault_root)

    # Case A: Empty task title raises ValidationError inside post-adapter proposal loop
    r_bad = runs.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        working_directory=str(wt_dir),
    )
    finished_bad = runs.execute_with_adapter(
        r_bad.id,
        _BadProposalAdapter(
            [
                AgentProposal(
                    proposal_type=ProposalType.CREATE_TASK,
                    payload={"title": "Valid first proposal"},
                ),
                AgentProposal(
                    proposal_type=ProposalType.CREATE_TASK,
                    payload={"title": "   "},  # Invalid!
                ),
            ]
        ),
    )
    assert finished_bad.status == RunStatus.FAILED
    # Partial first proposal from the failed turn was rolled back cleanly
    assert ApprovalService(db_conn).list_approvals(proj.id) == []

    # Case B: Jail-escaping proposal records GUARDRAIL + ERROR traces and marks FAILED
    r_sec = runs.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        working_directory=str(wt_dir),
    )
    finished_sec = runs.execute_with_adapter(
        r_sec.id,
        _BadProposalAdapter(
            [
                AgentProposal(
                    proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
                    payload={"rel_path": ".obsidian/evil.md", "content": "pwn"},
                )
            ]
        ),
    )
    assert finished_sec.status == RunStatus.FAILED
    trace_types = [t.event_type for t in runs.list_traces(r_sec.id)]
    assert TraceEventType.GUARDRAIL in trace_types
    assert TraceEventType.ERROR in trace_types

    # Subsequent WORKSPACE_WRITE run on the same work item & directory is NOT blocked!
    r_next = runs.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        working_directory=str(wt_dir),
        start_immediately=True,
    )
    assert r_next.status == RunStatus.RUNNING


def test_finding5_secret_redaction_covers_aws_jwt_google_and_db_uris() -> None:
    jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    google_key = "AIzaSyD-9876543210abcdefghijklmnopqrstuvw"
    aws_secret = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    pg_uri = "postgres://admin:s3cr3tPass!@db.internal.local:5432/prod"
    redis_uri = "redis://default:myRedisPass123@127.0.0.1:6379/0"

    sample = (
        f"AWS_SECRET_ACCESS_KEY={aws_secret}\n"
        f"jwt={jwt}\n"
        f"gkey={google_key}\n"
        f"db={pg_uri}\n"
        f"cache={redis_uri}\n"
    )
    redacted, changed = redact_secrets(sample)
    assert changed is True
    for leaked in (aws_secret, jwt, google_key, "s3cr3tPass!", "myRedisPass123"):
        assert leaked not in redacted

    # Legitimate token count telemetry fields must NOT be falsely redacted
    telemetry_json, tel_redacted, _ = sanitize_payload(
        {"prompt_tokens": 123456, "completion_tokens": 654321}
    )
    assert tel_redacted is False
    assert "123456" in telemetry_json


def test_finding6_and_finding7_worktree_guards_for_queued_runs_and_item_types(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    assert temp_git_repo.exists()
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", default_branch="main"
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, settings)

    # Finding 7: Non-coding work items (research, docs) cannot allocate worktrees
    research_wi = wi_svc.create_work_item(
        project_id=proj.id, title="Investigate caching", kind=WorkItemKind.RESEARCH
    )
    with pytest.raises(ValidationError, match="coding work items"):
        wt_svc.ensure_worktree(research_wi.id)

    docs_wi = wi_svc.create_work_item(
        project_id=proj.id, title="Update docs", kind=WorkItemKind.DOCS
    )
    with pytest.raises(ValidationError, match="coding work items"):
        wt_svc.ensure_worktree(docs_wi.id)

    # Finding 7: Terminal work items (ABANDONED, DONE) cannot allocate worktrees
    abandoned_wi = wi_svc.create_work_item(
        project_id=proj.id, title="Dropped idea", kind=WorkItemKind.FEATURE
    )
    wi_svc.transition_status(abandoned_wi.id, WorkItemStatus.ABANDONED, actor=ActorType.HUMAN)
    with pytest.raises(ConflictError, match="terminal status"):
        wt_svc.ensure_worktree(abandoned_wi.id)

    # Finding 6: QUEUED run and PAUSED session block worktree removal
    coding_wi = wi_svc.create_work_item(
        project_id=proj.id, title="Build worker", kind=WorkItemKind.FEATURE
    )
    coding_wi = wt_svc.ensure_worktree(coding_wi.id)
    assert coding_wi.worktree_path is not None

    runs = RunService(db_conn, vault_root=settings.vault_root)
    queued_run = runs.create_run(
        project_id=proj.id,
        work_item_id=coding_wi.id,
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        working_directory=coding_wi.worktree_path,
        start_immediately=False,  # QUEUED
    )
    with pytest.raises(ConflictError, match="QUEUED"):
        wt_svc.remove_worktree(coding_wi.id, force_discard=True)

    runs.cancel_run(queued_run.id)

    sess_svc = SessionService(db_conn)
    sess = sess_svc.start_session(
        project_id=proj.id,
        work_item_id=coding_wi.id,
        session_kind=SessionKind.CODING,
        working_directory=coding_wi.worktree_path,
    )
    sess_svc.pause_session(sess.id)
    with pytest.raises(ConflictError, match="PAUSED"):
        wt_svc.remove_worktree(coding_wi.id, force_discard=True)

    sess_svc.end_session(sess.id)
    removed = wt_svc.remove_worktree(coding_wi.id, force_discard=True)
    assert removed.worktree_path is None
