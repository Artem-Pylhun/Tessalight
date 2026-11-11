"""Proposal-only companion-mcp server for Tessella Project Companion."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any

from app.db import connect_db, init_db
from app.mcp.jsonrpc import JSONRPCServer
from app.models import NoteType, ProposalType, TraceEventType
from app.repositories.projects import ProjectRepository
from app.services import SecurityViolationError, ValidationError
from app.services.approvals import ApprovalService
from app.services.notes import NoteService
from app.services.obsidian import validate_relative_markdown_path
from app.services.runs import RunService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService


def create_companion_server(
    db_target: Path | sqlite3.Connection,
    *,
    vault_root: Path | None = None,
    default_project_id: int | None = None,
    default_work_item_id: int | None = None,
    default_run_id: int | None = None,
    run_token: str | None = None,
) -> JSONRPCServer:
    """Create a proposal-only companion-mcp server that records proposals in SQLite without direct mutation."""
    conn = db_target if isinstance(db_target, sqlite3.Connection) else connect_db(db_target)
    init_db(conn)

    resolved_vault = vault_root.expanduser().resolve() if vault_root is not None else None
    approvals_svc = ApprovalService(conn, vault_root=resolved_vault)
    runs_svc = RunService(conn, vault_root=resolved_vault)
    projects_repo = ProjectRepository(conn)
    tasks_svc = TaskService(conn)
    notes_svc = NoteService(conn)
    wi_svc = WorkItemService(conn)

    server = JSONRPCServer(server_name="tessella-companion-mcp")

    def _resolve_project_id(explicit_id: Any) -> int:
        if explicit_id is not None:
            return int(explicit_id)
        if default_project_id is not None:
            return default_project_id
        focused = projects_repo.get_focused()
        if focused is not None:
            return focused.id
        raise ValidationError("No project specified and no focused project found.")

    def _resolve_work_item_id(explicit_id: Any) -> int | None:
        if explicit_id is not None:
            return int(explicit_id)
        return default_work_item_id

    def _resolve_run_id(
        explicit_id: Any,
        *,
        project_id: int | None = None,
        explicit_token: Any = None,
    ) -> int | None:
        rid = int(explicit_id) if explicit_id is not None else default_run_id
        if rid is None:
            return None
        row = conn.execute(
            "SELECT project_id, work_item_id, run_token_hash FROM runs WHERE id = ?",
            (rid,),
        ).fetchone()
        if row is None:
            raise ValidationError(f"Run #{rid} does not exist.")
        if project_id is not None and int(row["project_id"]) != int(project_id):
            raise SecurityViolationError(
                f"Run #{rid} belongs to project #{row['project_id']}, not project #{project_id}."
            )
        expected_hash = str(row["run_token_hash"] or "").strip()
        if expected_hash:
            cand_token = (
                str(explicit_token).strip()
                if explicit_token is not None
                else (run_token or os.environ.get("TESSELLA_RUN_TOKEN") or "").strip()
            )
            if not cand_token:
                raise SecurityViolationError(
                    f"Run #{rid} requires a valid TESSELLA_RUN_TOKEN capability token."
                )
            cand_hash = hashlib.sha256(cand_token.encode("utf-8")).hexdigest()
            if cand_hash != expected_hash:
                raise SecurityViolationError(
                    f"Invalid TESSELLA_RUN_TOKEN capability token for run #{rid}."
                )
        return rid

    def _handle_ask_user(args: dict[str, Any]) -> dict[str, Any]:
        question = str(args.get("question", "")).strip()
        if not question:
            raise ValidationError("ask_user requires a non-empty 'question'.")
        proj_id = default_project_id
        if args.get("project_id") is not None:
            proj_id = int(args["project_id"])
        run_id = _resolve_run_id(
            args.get("run_id"),
            project_id=proj_id,
            explicit_token=args.get("run_token"),
        )
        if run_id is not None:
            runs_svc.record_trace(run_id, TraceEventType.QUESTION, {"question": question})
        return {"status": "recorded", "question": question, "run_id": run_id}

    def _handle_propose_task(args: dict[str, Any]) -> dict[str, Any]:
        title = str(args.get("title", "")).strip()
        if not title:
            raise ValidationError("propose_task requires a non-empty 'title'.")
        description = str(args.get("description", "")).strip()
        project_id = _resolve_project_id(args.get("project_id"))
        work_item_id = _resolve_work_item_id(args.get("work_item_id"))
        run_id = _resolve_run_id(
            args.get("run_id"),
            project_id=project_id,
            explicit_token=args.get("run_token"),
        )

        approval = approvals_svc.propose(
            project_id=project_id,
            work_item_id=work_item_id,
            run_id=run_id,
            proposal_type=ProposalType.CREATE_TASK,
            payload={"title": title, "description": description},
        )
        if run_id is not None:
            runs_svc.record_trace(
                run_id,
                TraceEventType.PROPOSAL,
                {"approval_id": approval.id, "proposal_type": str(ProposalType.CREATE_TASK)},
            )
        return {
            "approval_id": approval.id,
            "status": approval.status,
            "proposal_type": str(ProposalType.CREATE_TASK),
            "title": title,
        }

    def _handle_propose_obsidian_note(args: dict[str, Any]) -> dict[str, Any]:
        raw_rel = str(args.get("rel_path", "")).strip()
        clean_rel = validate_relative_markdown_path(raw_rel)
        content = str(args.get("content", ""))
        if not content.strip():
            raise ValidationError("propose_obsidian_note requires non-empty 'content'.")

        mode = str(args.get("mode", "write")).strip().lower()
        proposal_type = (
            ProposalType.APPEND_OBSIDIAN_NOTE
            if mode == "append"
            else ProposalType.WRITE_OBSIDIAN_NOTE
        )
        expected_sha256 = str(args.get("expected_sha256", "")).strip()
        base_content = str(args.get("base_content", ""))
        note_type = str(args.get("note_type", "general")).strip()
        title = str(args.get("title") or clean_rel).strip()

        project_id = _resolve_project_id(args.get("project_id"))
        work_item_id = _resolve_work_item_id(args.get("work_item_id"))
        run_id = _resolve_run_id(
            args.get("run_id"),
            project_id=project_id,
            explicit_token=args.get("run_token"),
        )

        payload: dict[str, Any] = {
            "rel_path": clean_rel,
            "content": content,
            "expected_sha256": expected_sha256,
            "base_content": base_content,
            "note_type": note_type,
            "title": title,
        }
        approval = approvals_svc.propose(
            project_id=project_id,
            work_item_id=work_item_id,
            run_id=run_id,
            proposal_type=proposal_type,
            payload=payload,
        )
        if run_id is not None:
            runs_svc.record_trace(
                run_id,
                TraceEventType.PROPOSAL,
                {"approval_id": approval.id, "proposal_type": str(proposal_type)},
            )
        return {
            "approval_id": approval.id,
            "status": approval.status,
            "proposal_type": str(proposal_type),
            "rel_path": clean_rel,
        }

    def _handle_propose_plan(args: dict[str, Any]) -> dict[str, Any]:
        title = str(args.get("title") or args.get("objective") or "").strip()
        if not title:
            raise ValidationError("propose_plan requires a non-empty 'title'.")
        steps = args.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValidationError("propose_plan requires a non-empty 'steps' list.")
        description = str(args.get("description") or args.get("overview", "")).strip()

        project_id = _resolve_project_id(args.get("project_id"))
        work_item_id = _resolve_work_item_id(args.get("work_item_id"))
        run_id = _resolve_run_id(
            args.get("run_id"),
            project_id=project_id,
            explicit_token=args.get("run_token"),
        )

        payload: dict[str, Any] = {
            "title": title,
            "description": description,
            "steps": steps,
        }
        if args.get("replan"):
            payload["replan"] = True
        approval = approvals_svc.propose(
            project_id=project_id,
            work_item_id=work_item_id,
            run_id=run_id,
            proposal_type=ProposalType.PROPOSE_PLAN,
            payload=payload,
        )
        if run_id is not None:
            runs_svc.record_trace(
                run_id,
                TraceEventType.PROPOSAL,
                {"approval_id": approval.id, "proposal_type": str(ProposalType.PROPOSE_PLAN)},
            )
        return {
            "approval_id": approval.id,
            "status": approval.status,
            "proposal_type": str(ProposalType.PROPOSE_PLAN),
            "title": title,
            "steps_count": len(steps),
        }

    def _handle_propose_work_item(args: dict[str, Any]) -> dict[str, Any]:
        title = str(args.get("title", "")).strip()
        if not title:
            raise ValidationError("propose_work_item requires a non-empty 'title'.")
        description = str(args.get("description", "")).strip()
        kind = str(args.get("kind", "feature")).strip()

        project_id = _resolve_project_id(args.get("project_id"))
        run_id = _resolve_run_id(
            args.get("run_id"),
            project_id=project_id,
            explicit_token=args.get("run_token"),
        )

        approval = approvals_svc.propose(
            project_id=project_id,
            work_item_id=None,
            run_id=run_id,
            proposal_type=ProposalType.CREATE_WORK_ITEM,
            payload={"title": title, "description": description, "kind": kind},
        )
        if run_id is not None:
            runs_svc.record_trace(
                run_id,
                TraceEventType.PROPOSAL,
                {"approval_id": approval.id, "proposal_type": str(ProposalType.CREATE_WORK_ITEM)},
            )
        return {
            "approval_id": approval.id,
            "status": approval.status,
            "proposal_type": str(ProposalType.CREATE_WORK_ITEM),
            "title": title,
        }

    server.register_tool(
        name="ask_user",
        description="Ask the user a structured clarification question without direct mutations.",
        input_schema={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Clarification question for the human."}
            },
            "required": ["question"],
        },
        handler=_handle_ask_user,
    )

    server.register_tool(
        name="propose_task",
        description="Propose creating a project task for human approval.",
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Task title."},
                "description": {"type": "string", "description": "Task description details."},
            },
            "required": ["title"],
        },
        handler=_handle_propose_task,
    )

    server.register_tool(
        name="propose_obsidian_note",
        description="Propose creating or updating an Obsidian Markdown note for human approval.",
        input_schema={
            "type": "object",
            "properties": {
                "rel_path": {
                    "type": "string",
                    "description": "Vault-relative Markdown path (e.g. 'Projects/Alpha/Decisions.md').",
                },
                "content": {"type": "string", "description": "Proposed note content."},
                "mode": {
                    "type": "string",
                    "enum": ["write", "append"],
                    "description": "Write new/overwrite ('write') or append ('append'). Default is 'write'.",
                },
                "expected_sha256": {
                    "type": "string",
                    "description": "Expected SHA-256 of target note before editing, or empty for new file.",
                },
                "title": {"type": "string", "description": "Optional human-readable title."},
                "note_type": {
                    "type": "string",
                    "enum": ["overview", "decision", "finding", "handoff", "general"],
                    "description": "Category of note.",
                },
            },
            "required": ["rel_path", "content"],
        },
        handler=_handle_propose_obsidian_note,
    )

    server.register_tool(
        name="propose_plan",
        description="Propose a plan with structured steps for human review and task conversion.",
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Plan title."},
                "steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of task titles or steps.",
                },
                "description": {"type": "string", "description": "Optional plan overview description."},
            },
            "required": ["title", "steps"],
        },
        handler=_handle_propose_plan,
    )

    server.register_tool(
        name="propose_work_item",
        description="Propose creating a new work item for human review.",
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Work item title."},
                "description": {"type": "string", "description": "Work item description."},
                "kind": {
                    "type": "string",
                    "enum": ["feature", "bug", "refactor", "research", "docs"],
                    "description": "Work item category.",
                },
            },
            "required": ["title"],
        },
        handler=_handle_propose_work_item,
    )

    # Register MCP Resources
    def _read_current_work_item(_uri: str) -> dict[str, Any]:
        wid = _resolve_work_item_id(None)
        if wid is None:
            return {"available": False}
        wi = wi_svc.get_work_item(wid)
        return asdict(wi)

    def _read_work_item_tasks(_uri: str) -> list[dict[str, Any]]:
        pid = _resolve_project_id(None)
        wid = _resolve_work_item_id(None)
        tasks = tasks_svc.list_tasks(pid, work_item_id=wid)
        return [asdict(t) for t in tasks]

    def _read_project_episodes(_uri: str) -> list[dict[str, Any]]:
        pid = _resolve_project_id(None)
        notes = notes_svc.list_notes(pid, note_type=NoteType.FINDING)
        return [asdict(n) for n in notes[:10]]

    server.register_resource(
        uri="tessella://work-item/current",
        name="Current Work Item",
        description="Metadata and status of the active Tessella work item.",
        handler=_read_current_work_item,
        mime_type="application/json",
    )
    server.register_resource(
        uri="tessella://work-item/tasks",
        name="Work Item Tasks",
        description="Structured step checklist and DAG dependencies for the active work item.",
        handler=_read_work_item_tasks,
        mime_type="application/json",
    )
    server.register_resource(
        uri="tessella://work-item/episodes",
        name="Project Episodic Memory",
        description="Recent episodic memory and findings notes for the project.",
        handler=_read_project_episodes,
        mime_type="application/json",
    )

    # Register MCP Prompts
    server.register_prompt(
        name="plan_work_item",
        description="Structured prompt template for decomposing a work item into verifiable steps.",
        arguments=[
            {"name": "objective", "description": "Work item objective", "required": True},
        ],
        handler=lambda a: (
            f"Decompose the following objective into an ordered implementation plan using `propose_plan` "
            f"with `files_hint`, `acceptance_criteria`, and `depends_on` for each step:\n\n"
            f"Objective: {a.get('objective', '')}"
        ),
    )
    server.register_prompt(
        name="implement_task",
        description="Structured prompt template for executing a single scoped task step.",
        arguments=[
            {"name": "task_title", "description": "Task title", "required": True},
            {"name": "files_hint", "description": "Comma-separated target files", "required": False},
        ],
        handler=lambda a: (
            f"Implement step: {a.get('task_title', '')}\n"
            f"Target files (files_hint): {a.get('files_hint', '(any relevant)')}\n"
            f"Stay strictly within scope and verify tests pass."
        ),
    )
    server.register_prompt(
        name="fix_failing_tests",
        description="Structured prompt template for diagnosing and fixing failing worktree tests.",
        arguments=[
            {"name": "test_output", "description": "Pytest failure output", "required": True},
        ],
        handler=lambda a: (
            f"Diagnose and fix the root cause of the following test failure:\n\n"
            f"{a.get('test_output', '')}"
        ),
    )
    server.register_prompt(
        name="write_handoff",
        description="Structured prompt template for proposing a durable Obsidian handoff note.",
        arguments=[
            {"name": "summary", "description": "Session progress summary", "required": False},
        ],
        handler=lambda a: (
            f"Propose a concise Obsidian handoff note via `propose_obsidian_note` summarizing "
            f"completed work, open questions, and next steps.\n{a.get('summary', '')}"
        ),
    )

    return server


def main() -> int:
    parser = argparse.ArgumentParser(description="Tessella proposal-only companion-mcp server")
    parser.add_argument("--db-path", default=None, help="Path to SQLite database")
    parser.add_argument("--vault-root", default=None, help="Root path of Obsidian vault")
    parser.add_argument("--project-id", type=int, default=None, help="Default project ID")
    parser.add_argument("--work-item-id", type=int, default=None, help="Default work item ID")
    parser.add_argument("--run-id", type=int, default=None, help="Default run ID")
    args = parser.parse_args()

    raw_db = args.db_path or os.environ.get("TESSELLA_DB_PATH")
    if not raw_db:
        raw_db = str(Path.home() / ".tessella" / "tessella.db")
    db_path = Path(raw_db).expanduser().resolve()

    raw_vault = args.vault_root or os.environ.get("TESSELLA_VAULT_ROOT") or os.environ.get("VAULT_ROOT")
    vault_path = Path(raw_vault).expanduser().resolve() if raw_vault else None

    def _env_int(name: str) -> int | None:
        raw = os.environ.get(name, "").strip()
        return int(raw) if raw else None

    server = create_companion_server(
        db_target=db_path,
        vault_root=vault_path,
        default_project_id=args.project_id if args.project_id is not None else _env_int("TESSELLA_PROJECT_ID"),
        default_work_item_id=args.work_item_id if args.work_item_id is not None else _env_int("TESSELLA_WORK_ITEM_ID"),
        default_run_id=args.run_id if args.run_id is not None else _env_int("TESSELLA_RUN_ID"),
    )
    server.run_stdio()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
