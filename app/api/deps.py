"""FastAPI dependency helpers and dashboard context builder."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import difflib
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.config import Settings
from app.db import connect_db
from app.models import ActorType, Approval
from app.services.approvals import ApprovalService
from app.services.obsidian import validate_relative_markdown_path
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "ui" / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


@dataclass(frozen=True, slots=True)
class ApprovalView:
    id: int
    project_id: int
    work_item_id: int | None
    run_id: int | None
    proposal_type: str
    status: str
    payload_json: str
    reviewer_note: str
    created_at: str
    decided_at: str | None
    executed_at: str | None
    payload: dict[str, Any]
    diff: str | None = None
    has_drift: bool = False
    drift_warning: str | None = None


def build_approval_views(
    approvals: list[Approval],
    vault_root: Path | None,
) -> list[ApprovalView]:
    views: list[ApprovalView] = []
    resolved_vault = vault_root.expanduser().resolve() if vault_root is not None else None

    for ap in approvals:
        try:
            payload = json.loads(ap.payload_json)
        except Exception:
            payload = {}

        diff: str | None = None
        has_drift = False
        drift_warning: str | None = None

        if ap.proposal_type in ("write_obsidian_note", "append_obsidian_note"):
            raw_rel = payload.get("rel_path", "")
            if resolved_vault is not None and raw_rel:
                try:
                    clean_rel = validate_relative_markdown_path(raw_rel)
                    target = (resolved_vault / clean_rel).resolve()
                    if target.is_relative_to(resolved_vault):
                        target_exists = target.exists() and target.is_file()
                        if target_exists:
                            cur_bytes = target.read_bytes()
                            cur_sha = hashlib.sha256(cur_bytes).hexdigest()
                            cur_text = cur_bytes.decode("utf-8", errors="replace")
                        else:
                            cur_sha = ""
                            cur_text = ""

                        # Only check drift for pending proposals
                        if ap.status == "PENDING":
                            exp_sha = payload.get("expected_sha256")
                            if exp_sha is not None:
                                clean_exp = exp_sha.strip().lower()
                                if not clean_exp and target_exists:
                                    has_drift = True
                                    drift_warning = "File already exists concurrently on disk."
                                elif clean_exp:
                                    if not target_exists:
                                        has_drift = True
                                        drift_warning = "Target file does not exist on disk."
                                    elif cur_sha.lower() != clean_exp:
                                        has_drift = True
                                        drift_warning = f"On-disk content drifted (current SHA: {cur_sha[:8]}..., expected: {clean_exp[:8]}...)."

                        prop_content = str(payload.get("content", ""))
                        if ap.proposal_type == "append_obsidian_note":
                            after_text = (
                                f"{cur_text.rstrip()}\n\n{prop_content.strip()}\n"
                                if cur_text.strip()
                                else f"{prop_content.strip()}\n"
                            )
                        else:
                            after_text = prop_content

                        diff_lines = list(
                            difflib.unified_diff(
                                cur_text.splitlines(keepends=True),
                                after_text.splitlines(keepends=True),
                                fromfile=f"a/{clean_rel}" if target_exists else "/dev/null",
                                tofile=f"b/{clean_rel}",
                            )
                        )
                        diff = "".join(diff_lines) if diff_lines else "No textual differences."
                except Exception:
                    pass

        views.append(
            ApprovalView(
                id=ap.id,
                project_id=ap.project_id,
                work_item_id=ap.work_item_id,
                run_id=ap.run_id,
                proposal_type=str(ap.proposal_type),
                status=str(ap.status),
                payload_json=ap.payload_json,
                reviewer_note=ap.reviewer_note,
                created_at=ap.created_at,
                decided_at=ap.decided_at,
                executed_at=ap.executed_at,
                payload=payload,
                diff=diff,
                has_drift=has_drift,
                drift_warning=drift_warning,
            )
        )
    return views


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_db(request: Request) -> Iterator[sqlite3.Connection]:
    settings = get_settings(request)
    conn = connect_db(settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request", "").lower() == "true"


def wants_json(request: Request) -> bool:
    accept = request.headers.get("Accept", "")
    content_type = request.headers.get("Content-Type", "")
    return "application/json" in accept or "application/json" in content_type


def build_dashboard_context(
    conn: sqlite3.Connection,
    settings: Settings,
) -> dict[str, Any]:
    project_svc = ProjectService(conn, settings)
    projects = project_svc.list_projects()
    focused = project_svc.get_focused_project()

    work_items = []
    allowed_map: dict[int, tuple[str, ...]] = {}
    pr_reviews: dict[int, dict[str, Any]] = {}
    approvals = []
    runs = []
    tasks = []
    briefing = None

    if focused is not None:
        wi_svc = WorkItemService(conn)
        work_items = wi_svc.list_work_items(focused.id)
        for item in work_items:
            allowed_map[item.id] = tuple(
                str(s) for s in wi_svc.allowed_transitions_for(item.status, actor=ActorType.HUMAN)
            )

        try:
            from app.services.worktrees import WorktreeService
            wt_svc = WorktreeService(conn, settings)
            for item in work_items:
                if item.branch_name and str(item.status) not in ("DONE", "ABANDONED"):
                    try:
                        pr_reviews[item.id] = wt_svc.get_worktree_diff(item.id)
                    except Exception:
                        pass
        except Exception:
            pass
        raw_approvals = ApprovalService(
            conn,
            max_payload_bytes=settings.trace_payload_max_bytes,
            vault_root=settings.vault_root,
        ).list_approvals(focused.id)
        approvals = build_approval_views(raw_approvals, settings.vault_root)
        runs = RunService(
            conn,
            trace_payload_max_bytes=settings.trace_payload_max_bytes,
            vault_root=settings.vault_root,
        ).list_runs(
            focused.id, limit=20
        )
        tasks = TaskService(conn).list_tasks(focused.id)

        # Index plans by work item
        wi_plans: dict[int, dict[str, Any]] = {}
        for ap in approvals:
            if ap.work_item_id and ap.proposal_type == "propose_plan":
                cur = wi_plans.get(ap.work_item_id, {})
                if ap.status == "PENDING":
                    cur["pending_plan"] = ap
                elif ap.status == "APPROVED":
                    cur["approved_plan"] = ap
                wi_plans[ap.work_item_id] = cur

        # Index latest run by work item
        wi_runs: dict[int, Any] = {}
        for r in runs:
            if r.work_item_id and r.work_item_id not in wi_runs:
                wi_runs[r.work_item_id] = r

        # Index tasks by work item
        wi_tasks: dict[int, list[Any]] = {}
        for t in tasks:
            if t.work_item_id:
                wi_tasks.setdefault(t.work_item_id, []).append(t)

        # Index latest runs by task ID
        import re
        task_runs: dict[int, Any] = {}
        for r in runs:
            m = re.search(r"Execute Task #(\d+):", r.prompt_text or "")
            if m:
                tid = int(m.group(1))
                if tid not in task_runs:
                    task_runs[tid] = r

        # Dynamically include BriefingService once Stage 6 module is present
        try:
            from app.services.briefing import BriefingService
        except ImportError:
            briefing = None
        else:
            briefing = BriefingService(conn, settings).build_briefing(focused.id)

    pending_approvals_count = sum(1 for a in approvals if a.status == "PENDING")
    open_tasks_count = sum(1 for t in tasks if str(t.status) == "OPEN")
    active_runs_count = sum(1 for r in runs if str(r.status) in ("QUEUED", "RUNNING"))
    active_worktrees_count = sum(1 for w in work_items if w.worktree_path and str(w.status) not in ("DONE", "ABANDONED"))

    return {
        "projects": projects,
        "focused_project": focused,
        "work_items": work_items,
        "allowed_transitions": allowed_map,
        "approvals": approvals,
        "runs": runs,
        "tasks": tasks,
        "briefing": briefing,
        "pr_reviews": pr_reviews,
        "wi_plans": wi_plans if focused is not None else {},
        "wi_runs": wi_runs if focused is not None else {},
        "wi_tasks": wi_tasks if focused is not None else {},
        "task_runs": task_runs if focused is not None else {},
        "settings": settings,
        "code_root": str(settings.code_root or ""),
        "vault_root": str(settings.vault_root or ""),
        "run_timeout_seconds": getattr(settings, "run_timeout_seconds", 600),
        "pending_approvals_count": pending_approvals_count,
        "open_tasks_count": open_tasks_count,
        "active_runs_count": active_runs_count,
        "active_worktrees_count": active_worktrees_count,
    }
