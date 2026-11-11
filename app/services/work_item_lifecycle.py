"""Work-item removal: soft abandon (keeps history) and hard delete (removes every linked row).

Neither operation ever deletes the Git branch or touches the Obsidian vault. Worktree folders are
removed with a plain (non-forced) ``git worktree remove``; uncommitted changes block removal unless
the human explicitly asks to discard them.
"""

from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

from app.config import Settings
from app.db import immediate_transaction
from app.models import ActorType, WorkItem, WorkItemStatus
from app.services import ConflictError, SecurityViolationError
from app.services.approvals import ApprovalService
from app.services.git_info import inspect_git_repo, run_git
from app.services.live_output import GLOBAL_LIVE_OUTPUT
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.sessions import SessionService
from app.services.work_items import ALLOWED_WORK_ITEM_TRANSITIONS, WorkItemService
from app.services.worktrees import _WORKTREE_TEST_CACHE, WorktreeService

ACTIVE_RUN_STATUSES = ("QUEUED", "RUNNING", "PAUSED_ON_USER")
ABANDON_REJECT_NOTE = "[system] work item abandoned"
EVENTS_DELETE_TRIGGER = "trg_work_item_events_no_delete"
DELETABLE_STATUSES = (WorkItemStatus.ABANDONED, WorkItemStatus.DONE)


def _require_human(actor: ActorType | str, what: str) -> ActorType:
    resolved = ActorType(str(actor))
    if resolved != ActorType.HUMAN:
        raise SecurityViolationError(f"Only a human may {what}.")
    return resolved


class WorkItemLifecycleService:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings
        self._items = WorkItemService(conn)
        self._projects = ProjectService(conn, settings)
        self._worktrees = WorktreeService(conn, settings)

    # ------------------------------------------------------------------ helpers
    def _active_runs(self, work_item_id: int) -> list[int]:
        marks = ",".join("?" for _ in ACTIVE_RUN_STATUSES)
        rows = self._conn.execute(
            f"SELECT id FROM runs WHERE work_item_id = ? AND status IN ({marks}) ORDER BY id",
            (work_item_id, *ACTIVE_RUN_STATUSES),
        ).fetchall()
        return [int(r["id"]) for r in rows]

    def _worktree_dir(self, item: WorkItem) -> Path | None:
        if not item.worktree_path:
            return None
        path = Path(item.worktree_path).resolve()
        return path if path.is_dir() else None

    def _is_dirty(self, wt_dir: Path) -> bool:
        return inspect_git_repo(wt_dir, max_commits=1).is_dirty

    def _prepare_worktree_for_removal(self, item: WorkItem, *, discard_changes: bool) -> Path | None:
        """Return the worktree folder to remove (or None). Refuses on uncommitted changes.

        Runs BEFORE any state is changed so a refusal leaves everything untouched.
        """
        wt_dir = self._worktree_dir(item)
        if wt_dir is None:
            return None
        if not self._is_dirty(wt_dir):
            return wt_dir
        if not discard_changes:
            raise ConflictError(
                f"Worktree of #{item.id} has uncommitted changes. Tick "
                "'Discard uncommitted changes' to throw them away, or commit/stash them first."
            )
        self._worktrees.discard_worktree_uncommitted(item.id)
        if self._is_dirty(wt_dir):
            raise ConflictError(
                f"Worktree of #{item.id} still has untracked files after discarding tracked changes. "
                f"Remove them by hand in {wt_dir} (Tessella never runs git clean), then retry."
            )
        return wt_dir

    def _remove_worktree_folder(self, item: WorkItem, wt_dir: Path | None) -> None:
        """Plain `git worktree remove` (never forced) + record it. Branch is never touched."""
        if not item.worktree_path:
            return
        if wt_dir is not None:
            project = self._projects.get_project(item.project_id)
            repo_path = self._projects.resolve_project_repo(project)
            res = run_git(repo_path, ["worktree", "remove", "--", str(wt_dir)])
            if res.returncode != 0:
                raise ConflictError(
                    f"git worktree remove failed: {res.stderr.strip() or res.stdout.strip()}"
                )
        self._items.record_worktree_removal(item.id, actor=ActorType.HUMAN, discarded=False)

    def _branch_info(self, item: WorkItem) -> tuple[str, Path | None, bool]:
        branch = item.branch_name or ""
        repo_path: Path | None = None
        exists = False
        try:
            project = self._projects.get_project(item.project_id)
            repo_path = self._projects.resolve_project_repo(project)
            if branch:
                exists = (
                    run_git(
                        repo_path, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
                    ).returncode
                    == 0
                )
        except Exception:
            pass
        return branch, repo_path, exists

    # ------------------------------------------------------------------ abandon
    def abandon(
        self,
        work_item_id: int,
        *,
        actor: ActorType | str = ActorType.HUMAN,
        discard_changes: bool = False,
        reason: str = "",
    ) -> WorkItem:
        _require_human(actor, "abandon a work item")
        item = self._items.get_work_item(work_item_id)
        if WorkItemStatus.ABANDONED not in ALLOWED_WORK_ITEM_TRANSITIONS[item.status]:
            raise ConflictError(f"Work item #{work_item_id} is {item.status} and cannot be abandoned.")

        wt_dir = self._prepare_worktree_for_removal(item, discard_changes=discard_changes)

        run_svc = RunService(self._conn, settings=self._settings)
        for run_id in self._active_runs(work_item_id):
            try:
                run_svc.cancel_run(run_id)
            except ConflictError:
                pass  # finished in the meantime

        approvals = ApprovalService(self._conn, vault_root=self._settings.vault_root)
        pending = self._conn.execute(
            """
            SELECT id FROM approvals
            WHERE status = 'PENDING'
              AND (work_item_id = ? OR run_id IN (SELECT id FROM runs WHERE work_item_id = ?))
            """,
            (work_item_id, work_item_id),
        ).fetchall()
        for row in pending:
            try:
                approvals.reject(int(row["id"]), reviewer_note=ABANDON_REJECT_NOTE)
            except ConflictError:
                pass  # decided concurrently

        sessions = SessionService(self._conn, self._settings)
        open_sessions = self._conn.execute(
            "SELECT id FROM agent_sessions WHERE work_item_id = ? AND status IN ('ACTIVE', 'PAUSED')",
            (work_item_id,),
        ).fetchall()
        for row in open_sessions:
            sessions.end_session(int(row["id"]))

        self._remove_worktree_folder(item, wt_dir)

        return self._items.transition_status(
            work_item_id,
            WorkItemStatus.ABANDONED,
            actor=ActorType.HUMAN,
            reason=reason.strip() or "Abandoned by user",
        )

    # ------------------------------------------------------------------ delete
    def delete(
        self,
        work_item_id: int,
        *,
        actor: ActorType | str = ActorType.HUMAN,
        discard_changes: bool = False,
    ) -> dict[str, Any]:
        _require_human(actor, "permanently delete a work item")
        item = self._items.get_work_item(work_item_id)
        if item.status not in DELETABLE_STATUSES:
            raise ConflictError(
                f"Work item #{work_item_id} is {item.status}; only ABANDONED or DONE items can be deleted."
            )
        active = self._active_runs(work_item_id)
        if active:
            raise ConflictError(f"Work item #{work_item_id} still has an active run (#{active[0]}).")
        open_sess = self._conn.execute(
            "SELECT id FROM agent_sessions WHERE work_item_id = ? AND status IN ('ACTIVE', 'PAUSED') LIMIT 1",
            (work_item_id,),
        ).fetchone()
        if open_sess is not None:
            raise ConflictError(f"Work item #{work_item_id} still has an open agent session.")

        branch, repo_path, branch_exists = self._branch_info(item)
        wt_dir = self._prepare_worktree_for_removal(item, discard_changes=discard_changes)
        self._remove_worktree_folder(item, wt_dir)

        counts = self._delete_rows(work_item_id)

        # Clean in-memory caches keyed by the work item / its runs.
        run_ids = counts.pop("_run_ids")
        for rid in run_ids:
            GLOBAL_LIVE_OUTPUT.discard(rid)
        _WORKTREE_TEST_CACHE.pop(work_item_id, None)
        try:
            from app.services.security_scanner import _WORKTREE_AUDIT_CACHE

            _WORKTREE_AUDIT_CACHE.pop(work_item_id, None)
        except Exception:
            pass

        if branch and branch_exists:
            cmd = f"git -C {repo_path} branch -D {branch}"
            message = (
                f"Deleted work item #{work_item_id}. Branch {branch} was kept — delete it yourself "
                f"if you no longer need it: {cmd}"
            )
        else:
            cmd = ""
            message = f"Deleted work item #{work_item_id}. No Git branch existed, nothing else to clean up."
        return {
            "work_item_id": work_item_id,
            "deleted": True,
            "branch_name": branch,
            "branch_kept": bool(branch and branch_exists),
            "branch_command": cmd,
            "message": message,
            "deleted_rows": counts,
        }

    def _delete_rows(self, work_item_id: int) -> dict[str, Any]:
        """Delete every row linked to the work item in ONE transaction. Returns per-table counts."""
        c = self._conn
        counts: dict[str, Any] = {}
        with immediate_transaction(c):
            run_ids = [
                int(r["id"])
                for r in c.execute(
                    """
                    SELECT id FROM runs WHERE work_item_id = ?
                       OR session_id IN (SELECT id FROM agent_sessions WHERE work_item_id = ?)
                    """,
                    (work_item_id, work_item_id),
                )
            ]
            run_set = f"({','.join(str(i) for i in run_ids) or 'NULL'})"
            approval_ids = [
                int(r["id"])
                for r in c.execute(
                    f"SELECT id FROM approvals WHERE work_item_id = ? OR run_id IN {run_set}",
                    (work_item_id,),
                )
            ]
            appr_set = f"({','.join(str(i) for i in approval_ids) or 'NULL'})"
            note_ids = [
                int(r["id"])
                for r in c.execute(
                    f"SELECT id FROM notes WHERE work_item_id = ? OR source_approval_id IN {appr_set}",
                    (work_item_id,),
                )
            ]
            note_set = f"({','.join(str(i) for i in note_ids) or 'NULL'})"

            def _del(table: str, sql: str, params: tuple[Any, ...] = ()) -> None:
                counts[table] = c.execute(sql, params).rowcount

            _del("trace_events", f"DELETE FROM trace_events WHERE run_id IN {run_set}")
            _del("spans", f"DELETE FROM spans WHERE work_item_id = ? OR run_id IN {run_set}", (work_item_id,))
            _del(
                "handoff_packets",
                f"DELETE FROM handoff_packets WHERE work_item_id = ? OR run_id IN {run_set}",
                (work_item_id,),
            )
            _del("tasks", f"DELETE FROM tasks WHERE work_item_id = ? OR source_approval_id IN {appr_set}", (work_item_id,))
            _del("approvals", f"DELETE FROM approvals WHERE id IN {appr_set}")
            _del("notes_fts", f"DELETE FROM notes_fts WHERE rowid IN {note_set} OR CAST(note_id AS INTEGER) IN {note_set}")
            _del("notes", f"DELETE FROM notes WHERE id IN {note_set}")
            _del("pr_review_comments", "DELETE FROM pr_review_comments WHERE work_item_id = ?", (work_item_id,))
            # work_item_events is ON DELETE RESTRICT and guarded by an append-only trigger. Only this
            # explicit, human-confirmed delete lifts the trigger: drop and recreate it (from its stored
            # SQL) inside this very transaction. SQLite DDL is transactional, so a failure rolls the
            # trigger back, and the write lock keeps other connections from seeing it dropped.
            trigger = c.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?", (EVENTS_DELETE_TRIGGER,)
            ).fetchone()
            if trigger is not None:
                c.execute(f"DROP TRIGGER {EVENTS_DELETE_TRIGGER}")
            _del("work_item_events", "DELETE FROM work_item_events WHERE work_item_id = ?", (work_item_id,))
            if trigger is not None:
                c.execute(trigger["sql"])
            _del("runs", f"DELETE FROM runs WHERE id IN {run_set}")
            _del("agent_sessions", "DELETE FROM agent_sessions WHERE work_item_id = ?", (work_item_id,))
            _del("work_items", "DELETE FROM work_items WHERE id = ?", (work_item_id,))
        counts["_run_ids"] = run_ids
        return counts
