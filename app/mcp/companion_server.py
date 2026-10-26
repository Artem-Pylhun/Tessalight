"""Proposal-only companion-mcp server for Tessella Project Companion."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any

from app.db import connect_db, init_db
from app.mcp.jsonrpc import JSONRPCServer
from app.models import ProposalType, TraceEventType
from app.repositories.projects import ProjectRepository
from app.services import ValidationError
from app.services.approvals import ApprovalService
from app.services.obsidian import validate_relative_markdown_path
from app.services.runs import RunService


def create_companion_server(
    db_target: Path | sqlite3.Connection,
    *,
    vault_root: Path | None = None,
    default_project_id: int | None = None,
    default_work_item_id: int | None = None,
    default_run_id: int | None = None,
) -> JSONRPCServer:
    """Create a proposal-only companion-mcp server that records proposals in SQLite without direct mutation."""
    conn = db_target if isinstance(db_target, sqlite3.Connection) else connect_db(db_target)
    init_db(conn)

    resolved_vault = vault_root.expanduser().resolve() if vault_root is not None else None
    approvals_svc = ApprovalService(conn, vault_root=resolved_vault)
    runs_svc = RunService(conn, vault_root=resolved_vault)
    projects_repo = ProjectRepository(conn)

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

    def _resolve_run_id(explicit_id: Any) -> int | None:
        if explicit_id is not None:
            return int(explicit_id)
        return default_run_id

    def _handle_ask_user(args: dict[str, Any]) -> dict[str, Any]:
        question = str(args.get("question", "")).strip()
        if not question:
            raise ValidationError("ask_user requires a non-empty 'question'.")
        run_id = _resolve_run_id(args.get("run_id"))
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
        run_id = _resolve_run_id(args.get("run_id"))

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
        run_id = _resolve_run_id(args.get("run_id"))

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
        title = str(args.get("title", "")).strip()
        if not title:
            raise ValidationError("propose_plan requires a non-empty 'title'.")
        steps = args.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValidationError("propose_plan requires a non-empty 'steps' list.")
        description = str(args.get("description") or args.get("overview", "")).strip()

        project_id = _resolve_project_id(args.get("project_id"))
        work_item_id = _resolve_work_item_id(args.get("work_item_id"))
        run_id = _resolve_run_id(args.get("run_id"))

        payload = {
            "title": title,
            "description": description,
            "steps": steps,
        }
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
        run_id = _resolve_run_id(args.get("run_id"))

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
