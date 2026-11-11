"""Project registry and focus routes."""

from __future__ import annotations

from dataclasses import asdict
import json
import sqlite3
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.api.deps import (
    build_dashboard_context,
    get_db,
    get_settings,
    is_htmx,
    return_url,
    templates,
    wants_json,
)
from app.config import Settings
from app.services.projects import ProjectService

router = APIRouter(prefix="/projects", tags=["projects"])


@router.get("")
def list_projects(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    svc = ProjectService(conn, settings)
    projects = svc.list_projects()
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/projects.html",
            context=ctx,
        )
    return JSONResponse([asdict(p) for p in projects])


@router.post("")
async def create_project(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)

    raw_focus = data.get("focus", False)
    focus_flag = (
        raw_focus.strip().lower() in ("1", "true", "yes", "on")
        if isinstance(raw_focus, str)
        else bool(raw_focus)
    )

    svc = ProjectService(conn, settings)
    project = svc.register_project(
        name=str(data.get("name", "")),
        repo_path=str(data.get("repo_path", "")),
        alias=str(data["alias"]) if data.get("alias") else None,
        obsidian_path=str(data.get("obsidian_path", "")),
        preferred_adapter=str(data.get("preferred_adapter", "noop")),
        default_branch=str(data.get("default_branch", "main")),
        test_command=str(data.get("test_command", "")),
        focus=focus_flag,
        auto_init=True,
    )

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/projects.html",
            context=ctx,
        )
    if wants_json(request):
        body = asdict(project)
        if svc.last_warnings:
            body["warnings"] = list(svc.last_warnings)
        return JSONResponse(body, status_code=201)
    toast = f"Registered {project.name}"
    if svc.last_warnings:
        toast += " — warning: " + "; ".join(svc.last_warnings)
    return RedirectResponse(url=f"/?{urlencode({'toast': toast[:300]})}", status_code=303)


@router.post("/{project_id}/focus")
def focus_project(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    svc = ProjectService(conn, settings)
    focused = svc.focus_project(project_id)

    if is_htmx(request):
        return Response(status_code=200, headers={"HX-Redirect": "/"})
    if wants_json(request):
        return JSONResponse(asdict(focused))
    return RedirectResponse(url="/", status_code=303)


@router.post("/{project_id}/adapter")
async def update_project_adapter(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)

    adapter_val = str(data.get("preferred_adapter", "")).strip()
    svc = ProjectService(conn, settings)
    updated = svc.update_project(project_id, preferred_adapter=adapter_val)

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/projects.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(updated))
    return RedirectResponse(url="/", status_code=303)


@router.post("/{project_id}/test-command")
async def set_project_test_command(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Set the project's custom test command; an empty value clears it (auto-detect)."""
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)
    command = str(data.get("test_command", "")).strip()
    updated = ProjectService(conn, settings).update_project(project_id, test_command=command)
    if wants_json(request):
        return JSONResponse(asdict(updated))
    from app.api.deps import safe_return_to, toast_url

    msg = f"Test command set to {command}" if command else "Test command cleared (auto-detect)"
    target = safe_return_to(data.get("return_to"), "/")
    return RedirectResponse(url=toast_url(target, msg), status_code=303)


@router.post("/{project_id}/auto-approve-notes")
async def set_auto_approve_generated_notes(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Toggle the per-project standing approval for Tessella-generated (deterministic) notes."""
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)
    raw = data.get("enabled", data.get("auto_approve_generated_notes", ""))
    enabled = str(raw).strip().lower() in ("1", "true", "on", "yes")
    updated = ProjectService(conn, settings).update_project(
        project_id, auto_approve_generated_notes=enabled
    )
    if wants_json(request):
        return JSONResponse(asdict(updated))
    from app.api.deps import back_redirect

    state = "ON" if enabled else "OFF"
    return await back_redirect(
        request, RedirectResponse(url=f"/?toast=Auto-write+generated+notes+{state}", status_code=303)
    ) or RedirectResponse(url="/", status_code=303)


@router.post("/{project_id}/seed-obsidian")
def seed_project_obsidian_docs(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    created_ids = ProjectService(conn, settings).seed_obsidian_docs_proposals(project_id)
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/approvals.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse({"approval_ids": created_ids, "count": len(created_ids)}, status_code=201)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{project_id}/seed-from-vault")
async def seed_project_from_cross_project_vault(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.knowledge_reuse import KnowledgeReuseService

    query = ""
    if "application/json" in request.headers.get("Content-Type", ""):
        data = await request.json()
        query = str(data.get("query") or "").strip()
    else:
        form = await request.form()
        query = str(form.get("query") or "").strip()

    approval = KnowledgeReuseService(conn, settings).propose_project_starter_knowledge(
        project_id,
        query=query,
    )
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/approvals.html",
            context=ctx,
        )
    if wants_json(request):
        return JSONResponse(asdict(approval), status_code=201)
    return RedirectResponse(url="/", status_code=303)


@router.post("/{project_id}/scan")
async def scan_project_codebase(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    topology, created_ids = ProjectService(conn, settings).scan_and_propose_obsidian_docs(project_id)
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        resp = templates.TemplateResponse(
            request=request,
            name="partials/approvals.html",
            context=ctx,
        )
        msg = f"🔍 Codebase scanned! {len(created_ids)} note proposals added to Approval Queue." if created_ids else "🔍 Codebase scanned! Note proposals are already up to date in Approval Queue."
        resp.headers["HX-Trigger"] = json.dumps({"showToast": {"message": msg, "kind": "ok"}})
        return resp
    if wants_json(request):
        return JSONResponse(
            {
                "project_name": topology.project_name,
                "summary": topology.summary_description,
                "primary_language": topology.primary_language,
                "components": [
                    {
                        "name": c.name,
                        "type": str(c.component_type),
                        "language": c.language,
                        "framework": c.framework,
                        "ports": list(c.ports),
                        "start_command": c.start_command,
                    }
                    for c in topology.components
                ],
                "detected_ports": list(topology.detected_ports),
                "approval_ids": created_ids,
            },
            status_code=201,
        )
    return RedirectResponse(url=await return_url(request), status_code=303)


@router.get("/{project_id}/rules-sync/preview")
def preview_rules_sync_endpoint(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.rules_sync import RulesSyncService

    svc = RulesSyncService(conn, settings)
    preview = svc.preview_sync(project_id)
    return JSONResponse(preview)


@router.post("/{project_id}/rules-sync")
def apply_rules_sync_endpoint(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.rules_sync import RulesSyncService

    svc = RulesSyncService(conn, settings)
    result = svc.apply_sync(project_id)
    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        resp = templates.TemplateResponse(
            request=request,
            name="partials/approvals.html",
            context=ctx,
        )
        written = result.get("written", [])
        if written:
            msg = f"🔄 Rules synced! Updated: {', '.join(written)}"
            kind = "ok"
        else:
            msg = "🔄 In-repo rules (.cursorrules, AGENTS.md, docs/DECISIONS.md) are already up to date."
            kind = "info"
        resp.headers["HX-Trigger"] = json.dumps({"showToast": {"message": msg, "kind": kind}})
        return resp
    return JSONResponse(result, status_code=200)


@router.get("/{project_id}/client-report")
def get_client_report_endpoint(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.client_reports import ClientReportService

    svc = ClientReportService(conn)
    report = svc.generate_report(project_id)
    if is_htmx(request):
        return templates.TemplateResponse(
            request=request,
            name="partials/client_report_modal.html",
            context={
                "request": request,
                "report": report,
                "project_id": project_id,
            },
        )
    return JSONResponse(report)


@router.post("/{project_id}/client-report/propose-note")
def propose_client_report_note_endpoint(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.approvals import ApprovalService
    from app.services.client_reports import ClientReportService

    svc = ClientReportService(conn)
    report = svc.generate_report(project_id)

    appr_svc = ApprovalService(conn, vault_root=settings.vault_root)
    approval = appr_svc.propose(
        project_id=project_id,
        proposal_type="write_obsidian_note",
        payload={
            "rel_path": report["suggested_rel_path"],
            "content": report["markdown"],
        },
    )

    if is_htmx(request):
        ctx = build_dashboard_context(conn, settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/approvals.html",
            context=ctx,
        )
    return JSONResponse({"approval_id": approval.id, "status": approval.status}, status_code=201)


@router.get("/{project_id}/client-report/export")
def export_client_report_endpoint(
    project_id: int,
    request: Request,
    download: int = 0,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.client_reports import ClientReportService

    svc = ClientReportService(conn)
    html_content = svc.generate_html_report(project_id)
    report_data = svc.generate_report(project_id)

    headers = {}
    if download:
        filename = f"client-report-{report_data['date_stamp']}.html"
        headers["Content-Disposition"] = f'attachment; filename="{filename}"'

    return HTMLResponse(content=html_content, status_code=200, headers=headers)

@router.get("/{project_id}/notes/search")
def search_project_notes(
    project_id: int,
    request: Request,
    q: str = "",
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Read-only live vault search; returns only path-jailed vault Markdown notes."""
    from app.repositories.notes import NoteRepository
    from app.services.obsidian import ObsidianBriefingReader

    ProjectService(conn, settings).get_project(project_id)
    query = (q or "").strip()[:200]
    hits: list[dict[str, str]] = []
    if query:
        reader = ObsidianBriefingReader(settings.vault_root)
        for note in NoteRepository(conn).search_fts(project_id, query, limit=30):
            if not note.obsidian_rel_path:
                continue
            try:
                reader.resolve_safe_markdown_path(note.obsidian_rel_path)
            except Exception:
                continue
            flat = " ".join(note.content.split())
            hits.append(
                {
                    "title": note.title,
                    "rel_path": note.obsidian_rel_path,
                    "preview": flat[:160],
                    "note_type": str(note.note_type),
                }
            )
            if len(hits) >= 10:
                break
    return templates.TemplateResponse(
        request=request,
        name="partials/notes_search_results.html",
        context={"hits": hits, "query": query},
    )


def _render_eval_matrix(request: Request, svc, project_id: int, status_code: int = 200) -> Response:
    from app.services.eval_harness import BUILTIN_SUITE_NAME

    return templates.TemplateResponse(
        request=request,
        name="partials/eval_matrix.html",
        context={
            "project_id": project_id,
            "evals": svc.list_recent(limit=30),
            "summary": svc.get_suite_summary(BUILTIN_SUITE_NAME),
            "pending": svc.pending_count(project_id),
        },
        status_code=status_code,
    )


@router.get("/{project_id}/evals")
def list_project_evals(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.services.eval_harness import EvalHarnessService

    ProjectService(conn, settings).get_project(project_id)
    svc = EvalHarnessService(conn, settings)
    return _render_eval_matrix(request, svc, project_id)


@router.post("/{project_id}/evals/run")
def run_project_evals(
    project_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Enqueue the built-in eval suite on the worker queue (never executes in-request)."""
    from app.services.eval_harness import EvalHarnessService

    project = ProjectService(conn, settings).get_project(project_id)
    svc = EvalHarnessService(conn, settings)
    run_ids = svc.enqueue_suite(project)
    worker = getattr(request.app.state, "worker", None)
    if worker is not None:
        worker.notify()
    if is_htmx(request):
        return _render_eval_matrix(request, svc, project_id, status_code=202)
    return JSONResponse({"enqueued": run_ids}, status_code=202)
