"""Command-line interface for Tessella Project Companion."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import subprocess
import sys

from app.config import ConfigError, Settings, is_machine_specific_path, validate_loopback_host
from app.db import connect_db, init_db
from app.models import ActorType, WorkItemKind
from app.services import ServiceError
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tessella",
        description="Tessella — local-first personal project companion",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # init
    sub.add_parser("init", help="Initialize local data directory and SQLite schema")

    # doctor
    sub.add_parser("doctor", help="Verify local environment, SQLite WAL, Git, and roots")

    # project add / list / focus
    proj_parser = sub.add_parser("project", help="Manage registered projects")
    proj_sub = proj_parser.add_subparsers(dest="project_cmd", required=True)

    proj_add = proj_sub.add_parser("add", help="Register a project")
    proj_add.add_argument("name", help="Human-readable project name")
    proj_add.add_argument("--repo", required=True, dest="repo_path", help="Repository path (supports $CODE_ROOT)")
    proj_add.add_argument("--alias", default=None, help="Short CLI alias")
    proj_add.add_argument("--obsidian", default="", dest="obsidian_path", help="Obsidian folder inside $VAULT_ROOT")
    proj_add.add_argument("--branch", default="main", dest="default_branch", help="Default Git branch")
    proj_add.add_argument("--adapter", default="noop", dest="preferred_adapter", help="Preferred coding agent adapter")
    proj_add.add_argument("--test-cmd", default="", dest="test_command", help="Project test command")
    proj_add.add_argument("--focus", action="store_true", help="Set as current-focus project")

    proj_sub.add_parser("list", help="List registered projects")

    proj_focus = proj_sub.add_parser("focus", help="Set the current-focus project")
    proj_focus.add_argument("identifier", help="Project ID, slug, alias, or name")

    proj_update = proj_sub.add_parser("update", help="Update project adapter or configuration")
    proj_update.add_argument("identifier", help="Project ID, slug, alias, or name")
    proj_update.add_argument("--adapter", default=None, dest="preferred_adapter", help="Preferred adapter (antigravity, hermes, noop)")
    proj_update.add_argument("--obsidian", default=None, dest="obsidian_path", help="Obsidian folder inside $VAULT_ROOT")
    proj_update.add_argument("--branch", default=None, dest="default_branch", help="Default Git branch")
    proj_update.add_argument("--test-cmd", default=None, dest="test_command", help="Project test command")
    proj_update.add_argument(
        "--auto-approve-notes",
        default=None,
        choices=["on", "off"],
        dest="auto_approve_notes",
        help="Auto-write Tessella-generated notes (episodes & scan refresh); agent notes always need approval",
    )

    proj_seed = proj_sub.add_parser("seed-obsidian", help="Queue repository docs and guidelines into Obsidian approval queue")
    proj_seed.add_argument("--project", default=None, help="Project identifier (defaults to focused project)")

    proj_scan = proj_sub.add_parser("scan", help="Universally scan codebase and propose structured Obsidian notes")
    proj_scan.add_argument("--project", default=None, help="Project identifier (defaults to focused project)")

    proj_export = proj_sub.add_parser("export", help="Export portable project manifest")
    proj_export.add_argument("--output", "-o", default=None, help="Output JSON file path (defaults to stdout)")

    proj_import = proj_sub.add_parser("import", help="Import portable project manifest")
    proj_import.add_argument("manifest_file", help="Path to manifest JSON file")
    proj_import.add_argument("--overwrite", action="store_true", help="Overwrite existing project configurations")

    # work-item add / list
    wi_parser = sub.add_parser("work-item", help="Manage project work items")
    wi_sub = wi_parser.add_subparsers(dest="work_item_cmd", required=True)

    wi_add = wi_sub.add_parser("add", help="Create a new work item")
    wi_add.add_argument("title", help="Work item title")
    wi_add.add_argument("--project", default=None, help="Project identifier (defaults to focused project)")
    wi_add.add_argument(
        "--kind",
        default=str(WorkItemKind.FEATURE),
        choices=[str(k) for k in WorkItemKind],
        help="Work item category",
    )
    wi_add.add_argument("--description", default="", help="Optional description")

    wi_list = wi_sub.add_parser("list", help="List work items")
    wi_list.add_argument("--project", default=None, help="Project identifier (defaults to focused project)")
    wi_list.add_argument("--status", default=None, help="Filter by lifecycle status")

    # handoff
    handoff_parser = sub.add_parser("handoff", help="Create end-session handoff proposal and end active session")
    handoff_parser.add_argument("--project", default=None, help="Project identifier (defaults to focused project)")
    handoff_parser.add_argument("--work-item", dest="work_item", default=None, type=int, help="Work item ID")
    handoff_parser.add_argument("--session", dest="session", default=None, type=int, help="Session ID")
    handoff_parser.add_argument("--blockers", default=None, help="Blockers summary")
    handoff_parser.add_argument("--next-steps", default=None, help="Next steps summary")
    handoff_parser.add_argument("--notes", default=None, help="Custom summary notes")

    # serve
    serve_parser = sub.add_parser("serve", help="Run localhost FastAPI + HTMX dashboard")
    serve_parser.add_argument("--host", default="127.0.0.1", help="Loopback bind host (127.0.0.1 or localhost)")
    serve_parser.add_argument("--port", type=int, default=8780, help="Localhost TCP port (default: 8780)")
    serve_parser.add_argument("--app", "--desktop", dest="desktop_app", action="store_true", help="Open in standalone chromeless desktop window")

    # app / desktop / open standalone window
    for desktop_cmd in ("app", "desktop", "open"):
        app_parser = sub.add_parser(desktop_cmd, help="Launch or summon Tessella standalone desktop app window")
        app_parser.add_argument("--host", default="127.0.0.1", help="Loopback bind host (127.0.0.1 or localhost)")
        app_parser.add_argument("--port", type=int, default=8780, help="Localhost TCP port (default: 8780)")

    return parser


def _cmd_init(settings: Settings) -> int:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.worktrees_dir.mkdir(parents=True, exist_ok=True)
    init_db(settings.db_path)
    print(f"Initialized Tessella at {settings.data_dir}")
    print(f"Database: {settings.db_path}")
    print(f"Worktrees: {settings.worktrees_dir}")
    return 0


def _cmd_doctor(settings: Settings) -> int:
    ok = True
    py_ok = sys.version_info >= (3, 12)
    print(f"[{'OK' if py_ok else 'FAIL'}] Python {sys.version.split()[0]} (>=3.12 required)")
    if not py_ok:
        ok = False

    try:
        validate_loopback_host(settings.host)
        print(f"[OK] UI bind target: {settings.host}:{settings.port}")
    except ConfigError as exc:
        print(f"[FAIL] {exc}")
        ok = False

    try:
        git_proc = subprocess.run(
            ["git", "--version"],
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
        if git_proc.returncode == 0:
            print(f"[OK] {git_proc.stdout.strip()}")
        else:
            print(f"[FAIL] git check failed: {git_proc.stderr.strip()}")
            ok = False
    except OSError as exc:
        print(f"[FAIL] git executable not found: {exc}")
        ok = False

    init_db(settings.db_path)
    conn = connect_db(settings.db_path)
    try:
        wal = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
        fk = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        db_ok = wal == "wal" and fk == 1
        print(f"[{'OK' if db_ok else 'FAIL'}] SQLite ({settings.db_path}) journal_mode={wal} foreign_keys={fk}")
        if not db_ok:
            ok = False

        projects = ProjectService(conn, settings).list_projects()
        print(f"[INFO] Registered projects: {len(projects)}")
        for p in projects:
            if is_machine_specific_path(p.repo_path):
                print(f"[WARN] Project '{p.name}' uses machine-specific path '{p.repo_path}'; use $CODE_ROOT/... for multi-PC portability.")
            try:
                repo_path = settings.resolve_repo_path(p.repo_path)
                if not repo_path.exists():
                    print(f"[WARN] Project '{p.name}' repo directory does not exist on this machine: {repo_path}")
            except Exception as exc:
                print(f"[WARN] Project '{p.name}' cannot resolve repo path: {exc}")

            if p.obsidian_path:
                try:
                    obs_folder = settings.resolve_obsidian_folder(p.obsidian_path)
                    if obs_folder is not None and not obs_folder.exists():
                        print(f"[WARN] Project '{p.name}' Obsidian folder does not exist on this machine: {obs_folder}")
                except Exception as exc:
                    print(f"[WARN] Project '{p.name}' cannot resolve obsidian folder: {exc}")

            wi_svc = WorkItemService(conn)
            for item in wi_svc.list_work_items(p.id):
                if item.worktree_path:
                    wt_dir = Path(item.worktree_path)
                    if not wt_dir.exists():
                        print(f"[WARN] Work item #{item.id} ('{item.title}') has missing worktree directory: {wt_dir}. Run 'tessella work-item' to reassign or recreate.")
    finally:
        conn.close()

    if settings.code_root is not None:
        exists = settings.code_root.exists()
        print(f"[{'OK' if exists else 'WARN'}] CODE_ROOT={settings.code_root}")
    else:
        print("[INFO] CODE_ROOT not set")

    if settings.vault_root is not None:
        exists = settings.vault_root.exists()
        print(f"[{'OK' if exists else 'WARN'}] VAULT_ROOT={settings.vault_root}")
    else:
        print("[INFO] VAULT_ROOT not set")

    import shutil

    from app.desktop import find_app_mode_browser

    agy_found = shutil.which(settings.agy_bin)
    print(f"[{'OK' if agy_found else 'INFO'}] Antigravity CLI ({settings.agy_bin}): {agy_found or 'not found on PATH'}")
    hermes_found = shutil.which(settings.hermes_bin)
    print(f"[{'OK' if hermes_found else 'INFO'}] Hermes CLI ({settings.hermes_bin}): {hermes_found or 'not found on PATH'}")
    desktop_bin = find_app_mode_browser()
    print(f"[{'OK' if desktop_bin else 'INFO'}] Desktop App Window host: {desktop_bin or 'browser fallback'}")

    return 0 if ok else 1


def _resolve_target_project_id(
    conn_proj_svc: ProjectService,
    project_arg: str | None,
) -> int:
    if project_arg:
        return conn_proj_svc.get_project(project_arg).id
    focused = conn_proj_svc.get_focused_project()
    if focused is None:
        raise ConfigError("No focused project selected. Pass --project or run 'tessella project focus'.")
    return focused.id


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.command in ("serve", "app", "desktop", "open"):
            from dataclasses import replace

            validate_loopback_host(args.host)
            cfg = (
                replace(settings, host=args.host, port=args.port)
                if settings is not None
                else Settings.from_env(host=args.host, port=args.port)
            )
            if args.command in ("app", "desktop", "open") or getattr(args, "desktop_app", False):
                from app.desktop import launch_desktop_app

                return launch_desktop_app(cfg)

            import uvicorn

            from app.main import create_app

            app = create_app(cfg, start_worker=True)
            try:
                uvicorn.run(app, host=cfg.host, port=cfg.port)
            finally:
                app.state.worker.stop()
            return 0

        cfg = settings if settings is not None else Settings.from_env()

        if args.command == "init":
            return _cmd_init(cfg)

        if args.command == "doctor":
            return _cmd_doctor(cfg)

        init_db(cfg.db_path)
        conn = connect_db(cfg.db_path)
        try:
            proj_svc = ProjectService(conn, cfg)
            wi_svc = WorkItemService(conn)

            if args.command == "project":
                if args.project_cmd == "add":
                    proj = proj_svc.register_project(
                        name=args.name,
                        repo_path=args.repo_path,
                        alias=args.alias,
                        obsidian_path=args.obsidian_path,
                        preferred_adapter=args.preferred_adapter,
                        default_branch=args.default_branch,
                        test_command=args.test_command,
                        focus=bool(args.focus),
                    )
                    marker = "*" if proj.is_focused else " "
                    print(f"{marker} [{proj.id}] {proj.name} ({proj.slug}) -> {proj.repo_path}")
                    return 0

                if args.project_cmd == "list":
                    projects = proj_svc.list_projects()
                    if not projects:
                        print("No projects registered.")
                        return 0
                    for p in projects:
                        marker = "*" if p.is_focused else " "
                        alias_str = f" alias={p.alias}" if p.alias else ""
                        print(f"{marker} [{p.id}] {p.name} ({p.slug}){alias_str} repo={p.repo_path}")
                    return 0

                if args.project_cmd == "focus":
                    focused = proj_svc.focus_project(args.identifier)
                    print(f"Focused project [{focused.id}] {focused.name}")
                    return 0

                if args.project_cmd == "update":
                    updated = proj_svc.update_project(
                        args.identifier,
                        preferred_adapter=args.preferred_adapter,
                        obsidian_path=args.obsidian_path,
                        default_branch=args.default_branch,
                        test_command=args.test_command,
                        auto_approve_generated_notes=(
                            None if args.auto_approve_notes is None else args.auto_approve_notes == "on"
                        ),
                    )
                    print(
                        f"Updated project [{updated.id}] {updated.name} "
                        f"(adapter={updated.preferred_adapter}, branch={updated.default_branch}, "
                        f"auto_approve_notes={'on' if updated.auto_approve_generated_notes else 'off'})"
                    )
                    return 0

                if args.project_cmd == "seed-obsidian":
                    target_id = _resolve_target_project_id(proj_svc, args.project)
                    created = proj_svc.seed_obsidian_docs_proposals(target_id)
                    print(f"Queued {len(created)} Obsidian documentation proposals for human approval: {created}")
                    return 0

                if args.project_cmd == "scan":
                    target_id = _resolve_target_project_id(proj_svc, args.project)
                    topology, created = proj_svc.scan_and_propose_obsidian_docs(target_id)
                    print(f"[OK] Scanned {topology.project_name}: {topology.summary_description}")
                    print(f"     Primary Stack: {topology.primary_language}")
                    print(f"     Components: {len(topology.components)} detected")
                    for c in topology.components:
                        p_str = f" [ports: {', '.join(str(p) for p in c.ports)}]" if c.ports else ""
                        print(f"       - {c.name} ({c.component_type.value}): {c.language} ({c.framework or 'native'}){p_str}")
                    print(f"     Queued {len(created)} structured Obsidian note proposals for human approval: {created}")
                    return 0

                if args.project_cmd == "export":
                    from app.services.manifest import ManifestService

                    manifest = ManifestService(conn, cfg).export_manifest()
                    manifest_json = json.dumps(manifest, indent=2)
                    if args.output:
                        Path(args.output).write_text(manifest_json + "\n", encoding="utf-8")
                        print(f"Exported {len(manifest['projects'])} projects to {args.output}")
                    else:
                        print(manifest_json)
                    return 0

                if args.project_cmd == "import":
                    from app.services.manifest import ManifestService

                    manifest_path = Path(args.manifest_file)
                    if not manifest_path.exists():
                        raise ConfigError(f"Manifest file not found: {args.manifest_file}")
                    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
                    imported = ManifestService(conn, cfg).import_manifest(
                        manifest_data, overwrite=args.overwrite
                    )
                    print(f"Imported {len(imported)} projects from {args.manifest_file}")
                    return 0

            if args.command == "work-item":
                if args.work_item_cmd == "add":
                    project_id = _resolve_target_project_id(proj_svc, args.project)
                    item = wi_svc.create_work_item(
                        project_id=project_id,
                        title=args.title,
                        description=args.description,
                        kind=args.kind,
                        actor=ActorType.HUMAN,
                    )
                    print(f"[{item.id}] {item.status} ({item.kind}) {item.title}")
                    return 0

                if args.work_item_cmd == "list":
                    project_id = _resolve_target_project_id(proj_svc, args.project)
                    items = wi_svc.list_work_items(project_id, status=args.status)
                    if not items:
                        print("No work items found.")
                        return 0
                    for i in items:
                        wt = f" branch={i.branch_name}" if i.branch_name else ""
                        print(f"[{i.id}] {i.status} ({i.kind}) {i.title}{wt}")
                    return 0

            if args.command == "handoff":
                from app.services.handoffs import HandoffService

                project_id = _resolve_target_project_id(proj_svc, args.project)
                blockers = [b.strip() for b in args.blockers.split(",")] if args.blockers else None
                next_steps = [s.strip() for s in args.next_steps.split(",")] if args.next_steps else None
                res = HandoffService(conn, cfg).create_handoff(
                    project_id=project_id,
                    work_item_id=args.work_item,
                    session_id=args.session,
                    blockers=blockers,
                    next_steps=next_steps,
                    custom_notes=args.notes,
                )
                print(f"Created handoff proposal #{res.handoff_approval.id} -> {res.note_rel_path}")
                if res.session_id:
                    print(f"Ended session #{res.session_id}")
                return 0
        finally:
            conn.close()

    except (ConfigError, ServiceError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


def cli_entrypoint() -> None:
    raise SystemExit(main())


if __name__ == "__main__":
    cli_entrypoint()
