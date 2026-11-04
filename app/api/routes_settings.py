"""Settings and native folder picker routes."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from app.api.deps import (
    build_dashboard_context,
    get_db,
    get_settings,
    is_htmx,
    templates,
    wants_json,
)
from app.config import Settings, update_env_file
from app.services.folder_picker import pick_folder_native

router = APIRouter(prefix="", tags=["settings"])


@router.post("/api/browse-folder")
async def browse_folder(request: Request) -> JSONResponse:
    """Invoke native Windows folder dialog and return the chosen path."""
    initial_dir: str | None = None
    title: str = "Select Folder"

    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            body = await request.json()
            initial_dir = body.get("initial_dir")
            title = body.get("title") or title
        except Exception:
            pass
    else:
        # Check query params or form data
        params = request.query_params
        initial_dir = params.get("initial_dir")
        title = params.get("title") or title

    chosen = pick_folder_native(title=title, initial_dir=initial_dir)
    return JSONResponse({"path": chosen or ""})


@router.get("/settings/paths")
def get_path_settings(
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    """Return currently configured CODE_ROOT, VAULT_ROOT, and run_timeout_seconds."""
    return JSONResponse(
        {
            "code_root": str(settings.code_root or ""),
            "vault_root": str(settings.vault_root or ""),
            "run_timeout_seconds": getattr(settings, "run_timeout_seconds", 600),
        }
    )


@router.post("/settings/paths")
async def update_path_settings(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Save updated CODE_ROOT, VAULT_ROOT, and/or TESSELLA_RUN_TIMEOUT_SECONDS to .env and reload settings."""
    if request.headers.get("content-type", "").startswith("application/json"):
        data = await request.json()
    else:
        form = await request.form()
        data = dict(form)

    updates: dict[str, str] = {}
    if "code_root" in data and str(data["code_root"]).strip():
        updates["CODE_ROOT"] = str(data["code_root"]).strip()
    if "vault_root" in data and str(data["vault_root"]).strip():
        updates["VAULT_ROOT"] = str(data["vault_root"]).strip()
    if "run_timeout_seconds" in data and str(data["run_timeout_seconds"]).strip():
        try:
            val = int(str(data["run_timeout_seconds"]).strip())
            if val >= 30:
                updates["TESSELLA_RUN_TIMEOUT_SECONDS"] = str(val)
        except ValueError:
            pass

    if updates:
        update_env_file(updates)
        # Reload app settings
        new_settings = Settings.from_env()
        request.app.state.settings = new_settings

    if is_htmx(request):
        ctx = build_dashboard_context(conn, request.app.state.settings)
        return templates.TemplateResponse(
            request=request,
            name="partials/settings_drawer.html",
            context=ctx,
        )

    if wants_json(request):
        return JSONResponse({"status": "saved", "updated": updates})

    return RedirectResponse(url="/", status_code=303)
