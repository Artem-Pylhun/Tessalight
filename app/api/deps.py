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


def safe_return_to(value: object, default: str = "/") -> str:
    """Return ``value`` only if it is a same-origin relative path, else ``default``."""
    if not isinstance(value, str):
        return default
    v = value.strip()
    if not v.startswith("/") or v.startswith("//") or "\\" in v:
        return default
    if any(ord(c) < 32 for c in v) or "://" in v.split("?", 1)[0]:
        return default
    return v


async def return_url(request: Request, default: str = "/") -> str:
    """Redirect target from a form's hidden ``return_to`` (+ optional ``toast``) field."""
    from urllib.parse import urlencode

    if "application/json" in request.headers.get("Content-Type", ""):
        return default
    try:
        form = await request.form()
    except Exception:
        return default
    target = safe_return_to(form.get("return_to"), default)
    toast = str(form.get("toast", "")).strip()[:120]
    if toast and target != default:
        sep = "&" if "?" in target else "?"
        target = f"{target}{sep}{urlencode({'toast': toast})}"
    return target


def toast_url(target: str, toast: str, kind: str = "", *, limit: int = 300) -> str:
    """Append a (length-capped) ``toast`` query param (+ optional ``tk`` kind) to a redirect target."""
    from urllib.parse import urlencode

    params = {"toast": toast[:limit]}
    if kind in ("warn", "error"):
        params["tk"] = kind
    sep = "&" if "?" in target else "?"
    return f"{target}{sep}{urlencode(params)}"


async def form_return_to(request: Request) -> str:
    """FastAPI dependency: the form's validated ``return_to`` (+toast) target, or ``""``.

    Lets browser form posts (no JSON, no HX-Request) land back where they came from.
    """
    if is_htmx(request) or wants_json(request):
        return ""
    return await return_url(request, default="")


async def back_redirect(request: Request, fallback: Response | None = None) -> Response | None:
    """Redirect to the form's ``return_to`` for plain browser posts, else ``fallback``."""
    from fastapi.responses import RedirectResponse

    target = await form_return_to(request)
    if target:
        return RedirectResponse(url=target, status_code=303)
    return fallback


def wants_json(request: Request) -> bool:
    accept = request.headers.get("Accept", "")
    content_type = request.headers.get("Content-Type", "")
    return "application/json" in accept or "application/json" in content_type


def _mcp_server_status(settings: Settings) -> list[dict[str, Any]]:
    vault = settings.vault_root
    vault_ok = bool(vault and Path(vault).is_dir())
    db_ok = Path(settings.db_path).exists()
    return [
        {
            "name": "tessella-obsidian",
            "ok": vault_ok,
            "label": "stdio" if vault_ok else "no vault",
            "detail": str(vault) if vault_ok else "Set VAULT_ROOT to enable vault tools.",
        },
        {
            "name": "tessella-companion",
            "ok": db_ok,
            "label": "stdio" if db_ok else "no db",
            "detail": str(settings.db_path),
        },
    ]


def _adapter_health(focused: Any, settings: Settings) -> dict[str, Any]:
    import shutil

    from app.agents.factory import binary_for_adapter, canonical_adapter_name

    if focused is None:
        return {"ok": True, "label": "IDLE", "detail": "No project focused."}
    adapter = canonical_adapter_name(getattr(focused, "preferred_adapter", "noop"))
    binary = binary_for_adapter(adapter, settings)
    if binary is None:
        return {"ok": True, "label": "HEALTHY", "detail": "Offline noop adapter."}
    found = shutil.which(binary) or (binary if Path(binary).is_file() else None)
    if found:
        return {"ok": True, "label": "HEALTHY", "detail": found}
    return {"ok": False, "label": "CLI MISSING", "detail": f"{binary!r} not found on PATH."}


def build_step_views(
    conn: sqlite3.Connection,
    work_items: list[Any],
    wi_tasks: dict[int, list[Any]],
    project_test_command: str = "",
) -> dict[int, dict[str, Any]]:
    """Per work item step checklist: state, latest run status/error and commit SHA per task."""
    from app.services.step_chain import (
        STEP_REVERTED_ACTION,
        TESTS_SETUP_ERROR_ACTION,
        VERIFY_FAILED_PREFIX,
        list_step_commits,
        setup_error_warning,
    )
    from app.services.worktrees import _WORKTREE_TEST_CACHE, detect_worktree_test_runner

    views: dict[int, dict[str, Any]] = {}
    for wi in work_items:
        if str(wi.status) not in ("IN_PROGRESS", "BLOCKED_ON_USER", "READY_FOR_REVIEW"):
            continue
        tasks = sorted(wi_tasks.get(wi.id) or [], key=lambda t: t.id)
        if not tasks:
            continue
        wt = Path(wi.worktree_path) if wi.worktree_path else None
        steps: list[dict[str, Any]] = []
        commits: dict[int, str] = {}
        if wt is not None and wt.exists():
            try:
                commits = {tid: sha for tid, sha in list_step_commits(wt)}
            except Exception:
                commits = {}
        stale_after: dict[int, int] = {}
        setup_events: dict[int, dict[str, Any]] = {}
        for ev in conn.execute(
            "SELECT detail_json FROM work_item_events WHERE work_item_id = ? AND event_type = 'updated' ORDER BY id",
            (wi.id,),
        ).fetchall():
            try:
                det = json.loads(ev["detail_json"] or "{}")
            except ValueError:
                continue
            if det.get("action") == TESTS_SETUP_ERROR_ACTION and "task_id" in det:
                setup_events[int(det["task_id"])] = det
                continue
            if det.get("action") == STEP_REVERTED_ACTION and "task_id" in det:
                tid_ = int(det["task_id"])
                stale_after[tid_] = max(stale_after.get(tid_, 0), int(det.get("after_run_id") or 0))
        for idx, t in enumerate(tasks, start=1):
            # Runs that predate the latest revert of this step no longer describe its state.
            row = conn.execute(
                "SELECT id, status, error_message FROM runs WHERE task_id = ? AND id > ? ORDER BY id DESC LIMIT 1",
                (t.id, stale_after.get(int(t.id), 0)),
            ).fetchone()
            run_status = str(row["status"]) if row else ""
            run_error = str(row["error_message"] or "") if row else ""
            if str(t.status) == "DONE":
                state = "done"
            elif run_status == "RUNNING":
                state = "running"
            elif run_status == "QUEUED":
                state = "queued"
            elif run_status == "PAUSED_ON_USER":
                state = "paused"
            elif run_status == "FAILED":
                state = "failed"
            else:
                state = "open"
            full_sha = commits.get(int(t.id), "")
            verify_failed = False
            warning = ""
            reason = run_error if state == "failed" else ""
            if state == "failed" and (run_error.startswith(VERIFY_FAILED_PREFIX) or " rewrote " in run_error):
                if not full_sha:
                    # The flagged commit was reverted: the step is simply open again.
                    state, reason = "open", ""
                else:
                    verify_failed = run_error.startswith(VERIFY_FAILED_PREFIX)
                    kept = []
                    for ln in run_error.splitlines():
                        if " rewrote " in ln and ln.startswith("Step "):
                            warning = ln
                        else:
                            kept.append(ln)
                    reason = chr(10).join(kept).strip()
            sha = full_sha[:7] if state in ("done", "failed") else ""
            sev = setup_events.get(int(t.id))
            setup_warning = ""
            if sev and state == "done" and int(sev.get("after_run_id") or 0) > stale_after.get(int(t.id), 0):
                setup_warning = str(sev.get("warning") or "")
            steps.append(
                {
                    "task": t,
                    "index": idx,
                    "state": state,
                    "run_id": int(row["id"]) if row else None,
                    "run_error": reason if state == "failed" else "",
                    "sha": sha,
                    "revertable": bool(full_sha) and state in ("done", "failed"),
                    "verify_failed": verify_failed,
                    "warning": warning,
                    "setup_warning": setup_warning,
                }
            )
        done = sum(1 for s in steps if s["state"] == "done")
        running = next((s for s in steps if s["state"] in ("running", "queued")), None)
        failed = next((s for s in steps if s["state"] == "failed"), None)
        tests = _WORKTREE_TEST_CACHE.get(wi.id)
        tests_setup_error = bool(tests is not None and tests.get("status") == "setup_error")
        test_warning = ""
        if tests_setup_error:
            test_warning = setup_error_warning(str(tests.get("reason") or ""), str(tests.get("command") or ""))
        elif not (tests is not None and tests.get("passed")):
            test_warning = next((s_["setup_warning"] for s_ in reversed(steps) if s_["setup_warning"]), "")
        test_cmd = detect_worktree_test_runner(wt, project_test_command) if wt is not None else project_test_command.strip()
        summary = f"{done} of {len(steps)} steps done"
        if failed is not None:
            summary += f" \u00b7 step {failed['index']} failed"
        elif running is not None:
            summary += f" \u00b7 step {running['index']} {running['state']}"
        views[wi.id] = {
            "summary": summary,
            "revertable": sum(1 for s_ in steps if s_["revertable"]),
            "steps": steps,
            "done": done,
            "total": len(steps),
            "running": running,
            "failed": failed,
            "tests_failed": bool(
                tests is not None and not tests.get("passed", True) and not tests_setup_error
            ),
            "tests_setup_error": tests_setup_error,
            "test_warning": test_warning,
            "test_command": test_cmd,
            "test_source": "project setting" if project_test_command.strip() else "auto-detected",
        }
    return views


NOTE_PROPOSAL_TYPES = ("write_obsidian_note", "append_obsidian_note")


def note_origin_label(ap: ApprovalView) -> str:
    """Who wrote a note proposal: Tessella (deterministic) or an agent."""
    origin = str((ap.payload or {}).get("origin") or "")
    if origin == "tessella-generated":
        return "Tessella-generated episode"
    if origin == "tessella-scan":
        return "Tessella scan refresh"
    if ap.run_id is not None:
        return "agent-written"
    return "proposed note"


templates.env.globals["note_origin_label"] = note_origin_label


def build_wi_docs(work_items: list[Any], approvals: list[ApprovalView]) -> dict[int, dict[str, Any]]:
    """Per work item in READY_FOR_REVIEW/DONE: pending note proposals and system auto-written notes."""
    docs: dict[int, dict[str, Any]] = {}
    for wi in work_items:
        if str(wi.status) not in ("READY_FOR_REVIEW", "DONE"):
            continue
        mine = [a for a in approvals if a.work_item_id == wi.id and a.proposal_type in NOTE_PROPOSAL_TYPES]
        pending = [a for a in mine if a.status == "PENDING"]
        auto = [
            a for a in mine
            if a.status == "APPROVED" and a.reviewer_note.startswith("[system] auto-approved")
        ]
        if pending or auto:
            docs[wi.id] = {
                "pending": sorted(pending, key=lambda a: a.id),
                "auto": sorted(auto, key=lambda a: a.id),
            }
    return docs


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
    wi_steps: dict[int, dict[str, Any]] = {}
    wi_docs: dict[int, dict[str, Any]] = {}
    run_metrics: dict[str, Any] = {}
    latest_run_spans: list[Any] = []
    latest_run_traces: list[Any] = []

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

        if runs:
            try:
                latest_run_traces = RunService(
                    conn,
                    trace_payload_max_bytes=settings.trace_payload_max_bytes,
                    vault_root=settings.vault_root,
                ).list_traces(runs[0].id)
            except Exception:
                latest_run_traces = []

        try:
            from app.services.telemetry import TelemetryService

            tel = TelemetryService(conn)
            run_metrics = tel.get_project_metrics(focused.id)
            if runs:
                latest_run_spans = tel.list_spans_for_run(runs[0].id)
        except Exception:
            run_metrics = {}
            latest_run_spans = []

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

        # Documentation notes per work item in review/done: pending proposals and auto-written notes
        wi_docs = build_wi_docs(work_items, approvals)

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
            tid = getattr(r, "task_id", None)
            if tid is None:
                m = re.search(r"Execute Task #(\d+):", r.prompt_text or "")
                if m:
                    tid = int(m.group(1))
            if tid is not None and tid not in task_runs:
                task_runs[tid] = r

        wi_steps = build_step_views(conn, work_items, wi_tasks, focused.test_command)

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
        "run_metrics": run_metrics,
        "latest_run_spans": latest_run_spans,
        "latest_run_traces": latest_run_traces,
        "pr_reviews": pr_reviews,
        "wi_plans": wi_plans if focused is not None else {},
        "wi_docs": wi_docs,
        "wi_runs": wi_runs if focused is not None else {},
        "wi_tasks": wi_tasks if focused is not None else {},
        "wi_steps": wi_steps,
        "task_runs": task_runs if focused is not None else {},
        "settings": settings,
        "code_root": str(settings.code_root or ""),
        "vault_root": str(settings.vault_root or ""),
        "run_timeout_seconds": getattr(settings, "run_timeout_seconds", 600),
        "pending_approvals_count": pending_approvals_count,
        "open_tasks_count": open_tasks_count,
        "active_runs_count": active_runs_count,
        "active_worktrees_count": active_worktrees_count,
        "mcp_servers": _mcp_server_status(settings),
        "adapter_health": _adapter_health(focused, settings),
    }
