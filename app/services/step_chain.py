"""Step-by-step plan execution: shared task-run helper, no-change detection, and the chain hook.

Design:
- ``Implement`` enqueues ONE run for the first open task, tagged with ``CHAIN_MARKER``.
- When a tagged task run finishes COMPLETED (a run that changed nothing is turned into FAILED by
  ``RunService`` before this point), ``StepChainService.advance`` enqueues the next open task.
- When the last task is DONE the worktree tests run; on success (or when no test runner exists)
  the work item moves IN_PROGRESS -> READY_FOR_REVIEW. DONE is never set here: only a human confirms a merge.
"""

from __future__ import annotations

from collections.abc import Callable
import hashlib
from pathlib import Path
import re
import sqlite3
from typing import Any

from app.agents.base import CodingAgentAdapter
from app.config import Settings
from app.models import (
    ActorType,
    ExecutionMode,
    Run,
    SessionKind,
    Task,
    TaskStatus,
    TraceEventType,
    WorkflowType,
    WorkItemStatus,
)
from app.services import ConflictError, ValidationError
from app.services.git_info import run_git
from app.services.projects import ProjectService
from app.services.sessions import SessionService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService

# Destructive-change guard: a step that removes more than this share of a pre-existing tracked file's
# lines (files shorter than DESTRUCTIVE_MIN_LINES are ignored to avoid noise) is flagged and stops the chain.
DESTRUCTIVE_REMOVED_RATIO = 0.6
DESTRUCTIVE_MIN_LINES = 8
# How many leading lines of failing test output go into the run error / step row.
TEST_FAILURE_EXCERPT_LINES = 6
TEST_FAILURE_EXCERPT_CHARS = 500
VERIFY_FAILED_PREFIX = "Tests failed after step"
# work_item_events.detail action: runs of that task with id <= after_run_id are stale (the step was reverted).
STEP_REVERTED_ACTION = "step_reverted"
# work_item_events.detail action: the test command could not run after a step (setup problem, not a code failure).
TESTS_SETUP_ERROR_ACTION = "tests_setup_error"


def setup_error_warning(reason: str, command: str) -> str:
    """The visible warning shown on the step, the card, the review hint and in the run trace."""
    return (
        f"Test command couldn't run ({reason or 'setup error'}) \u2014 tests were skipped. "
        f"Check the project's test command: `{command}`."
    )

# work_item_id -> HEAD sha whose tests already passed (lets finish_if_all_done skip a duplicate run).
_VERIFIED_HEAD: dict[int, str] = {}

CHAIN_MARKER = "[tessella:chain]"
# Tags runs created by enqueue_task_run (Implement chain + per-step Run/Retry): these get per-step verification.
VERIFY_MARKER = "[tessella:verify]"
IMPLEMENT_MARKER = "[tessella:implement]"
TASK_PROMPT_RE = re.compile(r"Execute Task #(\d+):")

TOOL_CALL_HINT = (
    "It printed tool calls as text instead of executing them - the model probably doesn't "
    "support tool calling; try a tool-capable model or Claude Code."
)

_TOOL_NAMES = (
    "write_file|edit_file|patch|create_file|run_command|read_file|replace_in_file|"
    "apply_patch|str_replace|shell|bash|terminal|execute_command|delete_file"
)
_TEXT_TOOL_CALL_RE = re.compile(r'"name"\s*:\s*"(?:' + _TOOL_NAMES + r')"', re.IGNORECASE)

TEXT_MODE_RETRY_HINT = (
    "Your previous attempt printed tool calls as text. Use your write_file/patch tools; if you cannot call tools, "
    'output exactly one JSON object {"name": "write_file", "arguments": {"path": ..., "content": ...}} per file '
    "with the COMPLETE new file content (see the current file contents above)."
)

ChainAdapterFactory = Callable[[Run], CodingAgentAdapter]


def detect_text_tool_calls(text: str) -> bool:
    """True if assistant output contains a tool call printed as JSON text (name + arguments)."""
    if not text:
        return False
    return bool(_TEXT_TOOL_CALL_RE.search(text)) and '"arguments"' in text


def worktree_snapshot(wt_dir: str | Path | None) -> str | None:
    """Fingerprint of HEAD + working tree state, or None if not a readable git worktree."""
    if not wt_dir:
        return None
    p = Path(wt_dir)
    if not p.exists():
        return None
    head = run_git(p, ["rev-parse", "HEAD"])
    status = run_git(p, ["status", "--porcelain"])
    if head.returncode != 0 or status.returncode != 0:
        return None
    diff = run_git(p, ["diff", "HEAD"])
    h = hashlib.sha256()
    h.update(status.stdout.encode("utf-8", "replace"))
    h.update(b"\0")
    h.update((diff.stdout if diff.returncode == 0 else "").encode("utf-8", "replace"))
    return f"{head.stdout.strip()}:{h.hexdigest()}"


def task_id_for_run(run: Run) -> int | None:
    if run.task_id is not None:
        return run.task_id
    if run.prompt_text:
        m = TASK_PROMPT_RE.search(run.prompt_text)
        if m:
            return int(m.group(1))
    return None


_STEP_COMMIT_RE = re.compile(r'^(Revert ")?Task #(\d+): ')


def list_step_commits(wt_dir: str | Path) -> list[tuple[int, str]]:
    """Active (not yet reverted) step commits on the worktree branch as ``(task_id, sha)``, newest first."""
    res = run_git(
        Path(wt_dir),
        ["log", "--format=%H%x09%s", "--grep=^Task #[0-9]*:", '--grep=^Revert "Task #[0-9]*:'],
    )
    if res.returncode != 0:
        return []
    reverted: set[int] = set()
    seen: set[int] = set()
    out: list[tuple[int, str]] = []
    for line in res.stdout.splitlines():
        sha, _, subject = line.partition("\t")
        m = _STEP_COMMIT_RE.match(subject)
        if not m:
            continue
        tid = int(m.group(2))
        if tid in seen:
            continue
        if m.group(1):
            reverted.add(tid)
            continue
        seen.add(tid)
        if tid not in reverted:
            out.append((tid, sha))
    return out


def find_step_commit(wt_dir: str | Path, task_id: int) -> str | None:
    for tid, sha in list_step_commits(wt_dir):
        if tid == task_id:
            return sha
    return None


def step_number(tasks: list[Task], task_id: int) -> int:
    for idx, t in enumerate(tasks, start=1):
        if t.id == task_id:
            return idx
    return task_id


class StepChainService:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings
        self._tasks = TaskService(conn)
        self._wis = WorkItemService(conn)
        # Set by verify_step when the test runner itself could not run (the step is kept, tests skipped).
        self.setup_warning: str | None = None

    # -- helpers -----------------------------------------------------------------
    def has_active_write_run(self, work_item_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM runs WHERE work_item_id = ? AND execution_mode = 'WORKSPACE_WRITE' "
            "AND status IN ('QUEUED', 'RUNNING') LIMIT 1",
            (work_item_id,),
        ).fetchone()
        return row is not None

    def work_item_tasks(self, work_item_id: int) -> list[Task]:
        wi = self._wis.get_work_item(work_item_id)
        return sorted(
            self._tasks.list_tasks(wi.project_id, work_item_id=work_item_id), key=lambda t: t.id
        )

    def next_open_task(self, work_item_id: int) -> Task | None:
        for t in self.work_item_tasks(work_item_id):
            if t.status in (TaskStatus.OPEN, TaskStatus.IN_PROGRESS):
                return t
        return None

    # -- shared run creation (per-task route + Implement + chain) -----------------
    def enqueue_task_run(
        self,
        runs: Any,
        work_item_id: int,
        task_id: int,
        *,
        chain: bool,
        start_immediately: bool,
        actor: ActorType = ActorType.HUMAN,
    ) -> Run:
        if self.has_active_write_run(work_item_id):
            raise ConflictError(
                f"Work item #{work_item_id} already has a queued or running write run."
            )
        task = self._tasks.get_task(task_id)
        wi = self._wis.get_work_item(work_item_id)
        project = ProjectService(self._conn, self._settings).get_project(wi.project_id)
        adapter_name = project.preferred_adapter or "noop"

        if wi.status != WorkItemStatus.IN_PROGRESS:
            wi = self._wis.transition_status_flexible(
                wi.id,
                WorkItemStatus.IN_PROGRESS,
                actor=actor,
                reason=f"Executing Task #{task.id}",
            )
        wi = WorktreeService(self._conn, self._settings).ensure_worktree(wi.id)

        sess_svc = SessionService(self._conn, settings=self._settings)
        if sess_svc._repo.get_active_coding_for_work_item(wi.id) is None:
            sess_svc.start_session(
                project_id=wi.project_id,
                work_item_id=wi.id,
                session_kind=SessionKind.CODING,
                adapter_name=adapter_name,
                working_directory=wi.worktree_path or "",
            )

        prompt = (
            f"Execute Task #{task.id}: {task.title}\n"
            f"{('Description: ' + task.description) if task.description else ''}\n\n"
            f"Work Item #{wi.id}: {wi.title}\n"
            "Implement ONLY the changes required for this specific step inside the isolated Git worktree. "
            "Call your file-editing tools to make the changes (do not just print them). Test your work. "
            "Edit existing files in place; keep existing behaviour and tests passing unless the step says "
            "otherwise. Read a file before changing it."
        )
        if adapter_name == "hermes" and self._previous_attempt_printed_tool_calls(task.id):
            prompt += "\n" + TEXT_MODE_RETRY_HINT
        if chain:
            prompt += f"\n{CHAIN_MARKER}"
        prompt += f"\n{VERIFY_MARKER}"

        self._tasks.update_task_status(task.id, TaskStatus.IN_PROGRESS)
        try:
            return runs.create_run(
                project_id=wi.project_id,
                work_item_id=wi.id,
                task_id=task.id,
                workflow_type=WorkflowType.CONTINUE,
                execution_mode=ExecutionMode.WORKSPACE_WRITE,
                adapter_name=adapter_name,
                working_directory=wi.worktree_path or "",
                prompt_text=prompt,
                start_immediately=start_immediately,
            )
        except Exception:
            self._tasks.update_task_status(task.id, TaskStatus.OPEN)
            raise

    def _previous_attempt_printed_tool_calls(self, task_id: int) -> bool:
        row = self._conn.execute(
            "SELECT status, error_message FROM runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        return (
            row is not None
            and row["status"] == "FAILED"
            and "printed tool calls as text" in str(row["error_message"] or "")
        )

    # -- chain hook ----------------------------------------------------------------
    def advance(self, runs: Any, finished: Run, factory: ChainAdapterFactory | None) -> None:
        """Called after a chain-tagged task run COMPLETED: enqueue the next step or finish."""
        if finished.work_item_id is None:
            return
        wi = self._wis.get_work_item(finished.work_item_id)
        if wi.status != WorkItemStatus.IN_PROGRESS:
            return
        if self.has_active_write_run(wi.id):
            return
        nxt = self.next_open_task(wi.id)
        if nxt is not None:
            new_run = self.enqueue_task_run(
                runs,
                wi.id,
                nxt.id,
                chain=True,
                start_immediately=factory is not None,
                actor=ActorType.AGENT,
            )
            if factory is not None:
                runs.execute_with_adapter(
                    new_run.id, factory(new_run), chain_adapter_factory=factory
                )
            return
        self.finish_if_all_done(runs, wi.id, finished.id)

    def finish_if_all_done(self, runs: Any, work_item_id: int, run_id: int | None = None) -> str:
        """Run worktree tests once every step is DONE; hand over for review when they pass.

        Returns one of: "review", "review_untested" (tests could not run: moved to review with a
        warning), "tests_failed", "pending", "not_in_progress".

        A test *setup* error (missing runner, bad discovery directory, nothing collected) is not a failure
        of the code. Stopping would block the human on a problem the agent cannot fix, and the item still
        waits for a human review/merge, so it moves on with the warning kept in the review hint, the
        transition reason and the episodic note.
        """
        wi = self._wis.get_work_item(work_item_id)
        tasks = self.work_item_tasks(work_item_id)
        if not tasks or any(t.status != TaskStatus.DONE for t in tasks):
            return "pending"
        if wi.status != WorkItemStatus.IN_PROGRESS:
            return "not_in_progress"

        wt_svc = WorktreeService(self._conn, self._settings)
        passed = True
        untested = ""
        note = "no test runner available"
        try:
            head = self._head_sha(wi.worktree_path)
            if head and _VERIFIED_HEAD.get(wi.id) == head:
                result = {"passed": True}  # the last step's verification already ran on this exact commit
            else:
                result = wt_svc.run_worktree_tests(wi.id)
            if result.get("status") == "setup_error":
                untested = setup_error_warning(str(result.get("reason") or ""), str(result.get("command") or ""))
                note = "tests not run \u2014 test command error: " + untested
            else:
                passed = bool(result.get("passed"))
                note = "tests passed" if passed else f"tests failed (exit {result.get('exit_code')})"
        except ValidationError:
            passed = True
        except Exception as exc:  # test infrastructure problems must never mark anything DONE
            passed = False
            note = f"tests could not run: {exc}"

        if run_id is not None:
            try:
                runs.record_trace(
                    run_id,
                    TraceEventType.GUARDRAIL,
                    {
                        "event": "chain_finished",
                        "steps": len(tasks),
                        "passed": passed,
                        "tests_skipped": bool(untested),
                        "detail": note,
                    },
                )
            except Exception:
                pass
        if not passed:
            return "tests_failed"
        self._wis.transition_status(
            wi.id,
            WorkItemStatus.READY_FOR_REVIEW,
            actor=ActorType.AGENT,
            reason=f"All {len(tasks)} steps done; {note}",
        )
        from app.services.documentation import on_entered_review

        on_entered_review(self._conn, self._settings, wi.id)  # proposes docs; never raises
        return "review_untested" if untested else "review"

    # -- per-step verification ------------------------------------------------------
    @staticmethod
    def _head_sha(wt_dir: str | None) -> str:
        if not wt_dir or not Path(wt_dir).exists():
            return ""
        res = run_git(Path(wt_dir), ["rev-parse", "HEAD"])
        return res.stdout.strip() if res.returncode == 0 else ""

    @staticmethod
    def destructive_changes(wt_dir: str | Path) -> list[tuple[str, int, int]]:
        """Files of the HEAD commit that lost more than DESTRUCTIVE_REMOVED_RATIO of their lines.

        Returns ``(path, removed, original_lines)``; only pre-existing files count.
        """
        wt = Path(wt_dir)
        stat = run_git(wt, ["-c", "core.quotepath=off", "diff", "--numstat", "--no-renames", "HEAD~1", "HEAD"])
        if stat.returncode != 0:
            return []
        flagged: list[tuple[str, int, int]] = []
        for line in stat.stdout.splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3 or not parts[1].isdigit():
                continue  # binary ("-") or malformed
            removed = int(parts[1])
            path = parts[2]
            if removed == 0:
                continue
            old = run_git(wt, ["-c", "core.quotepath=off", "cat-file", "-p", f"HEAD~1:{path}"])
            if old.returncode != 0:
                continue  # new file in this step
            total = len(old.stdout.splitlines())
            if total >= DESTRUCTIVE_MIN_LINES and removed / total > DESTRUCTIVE_REMOVED_RATIO:
                flagged.append((path, removed, total))
        return flagged

    def verify_step(self, work_item_id: int, task_id: int) -> str | None:
        """Check the step commit just created at the worktree HEAD.

        Returns a failure message (run error) or None when the step is fine. Failing tests take
        precedence over the destructive-change warning; a missing test runner skips the test check.
        """
        wi = self._wis.get_work_item(work_item_id)
        if not wi.worktree_path or not Path(wi.worktree_path).exists():
            return None
        wt = Path(wi.worktree_path)
        n = step_number(self.work_item_tasks(work_item_id), task_id)

        warning: str | None = None
        try:
            flagged = self.destructive_changes(wt)
        except Exception:
            flagged = []
        if flagged:
            warning = "Step %d rewrote %s" % (
                n,
                "; ".join(f"{p} (removed {r} of {t} lines)" for p, r, t in flagged[:3]),
            )

        failure: str | None = None
        self.setup_warning = None
        try:
            result = WorktreeService(self._conn, self._settings).run_worktree_tests(wi.id)
            if result.get("status") == "setup_error":
                # The runner could not run: keep the step, skip the tests, but make it visible everywhere.
                _VERIFIED_HEAD.pop(wi.id, None)
                self.setup_warning = setup_error_warning(
                    str(result.get("reason") or ""), str(result.get("command") or "")
                )
                self._record_setup_warning(wi.id, task_id, result, self.setup_warning)
            elif result.get("passed"):
                _VERIFIED_HEAD[wi.id] = self._head_sha(wi.worktree_path)
            else:
                _VERIFIED_HEAD.pop(wi.id, None)
                lines = [ln for ln in str(result.get("output") or "").splitlines() if ln.strip()]
                excerpt = "\n".join(lines[:TEST_FAILURE_EXCERPT_LINES])[:TEST_FAILURE_EXCERPT_CHARS]
                failure = f"{VERIFY_FAILED_PREFIX} {n}: {excerpt}"
        except ValidationError:
            pass  # no test runner available: skip
        except Exception as exc:
            failure = f"{VERIFY_FAILED_PREFIX} {n}: tests could not run: {exc}"
        if failure and warning:
            return f"{failure}\n{warning}"
        return failure or warning

    def _record_setup_warning(self, work_item_id: int, task_id: int, result: dict, warning: str) -> None:
        """Persist the setup-error warning for the step (``tests_setup_error`` work-item event)."""
        from app.models import WorkItemEventType
        from app.repositories.work_items import WorkItemRepository

        row = self._conn.execute("SELECT MAX(id) AS m FROM runs WHERE task_id = ?", (task_id,)).fetchone()
        WorkItemRepository(self._conn).append_event(
            work_item_id=work_item_id,
            event_type=WorkItemEventType.UPDATED,
            actor=ActorType.AGENT,
            detail={
                "action": TESTS_SETUP_ERROR_ACTION,
                "task_id": task_id,
                "after_run_id": int(row["m"] or 0),
                "command": str(result.get("command") or ""),
                "reason": str(result.get("reason") or ""),
                "warning": warning,
            },
        )

    # -- revert (human action; git revert in the worktree only) -------------------------
    def _revert_guard(self, work_item_id: int):
        wi = self._wis.get_work_item(work_item_id)
        if not wi.worktree_path or not Path(wi.worktree_path).exists():
            raise ValidationError(f"Work item #{work_item_id} has no worktree.")
        if wi.status != WorkItemStatus.IN_PROGRESS:
            raise ConflictError("Steps can only be reverted while the work item is In progress.")
        if self.has_active_write_run(work_item_id):
            raise ConflictError(f"Work item #{work_item_id} has a queued or running write run.")
        wt = Path(wi.worktree_path)
        st = run_git(wt, ["status", "--porcelain"])
        if st.returncode != 0 or st.stdout.strip():
            raise ConflictError(
                "The worktree has uncommitted changes; commit or discard them before reverting a step."
            )
        return wi, wt

    def _record_step_reverted(self, work_item_id: int, task_ids: list[int]) -> None:
        """Append a ``step_reverted`` marker per task so older run outcomes stop colouring the step view."""
        from app.models import WorkItemEventType
        from app.repositories.work_items import WorkItemRepository

        repo = WorkItemRepository(self._conn)
        for tid in task_ids:
            row = self._conn.execute("SELECT MAX(id) AS m FROM runs WHERE task_id = ?", (tid,)).fetchone()
            repo.append_event(
                work_item_id=work_item_id,
                event_type=WorkItemEventType.UPDATED,
                actor=ActorType.HUMAN,
                detail={
                    "action": STEP_REVERTED_ACTION,
                    "task_id": tid,
                    "after_run_id": int(row["m"] or 0),
                },
            )

    def _revert_commit(self, wt: Path, sha: str, n: int) -> None:
        res = run_git(wt, ["revert", "--no-edit", sha])
        if res.returncode != 0:
            run_git(wt, ["revert", "--abort"])
            raise ConflictError(
                f"Reverting step {n} conflicts with later changes (later steps depend on it). "
                "Revert the later steps first (newest first); the worktree was left unchanged."
            )

    def revert_step(self, work_item_id: int, task_id: int) -> str:
        """Revert one step's commit with ``git revert`` and reopen its task. Returns a summary."""
        wi, wt = self._revert_guard(work_item_id)
        task = self._tasks.get_task(task_id)
        if task.work_item_id != wi.id:
            raise ValidationError(f"Task {task_id} does not belong to work item {work_item_id}.")
        n = step_number(self.work_item_tasks(wi.id), task_id)
        sha = find_step_commit(wt, task_id)
        if sha is None:
            raise ConflictError(f"No commit found for step {n} (nothing to revert).")
        self._revert_commit(wt, sha, n)
        self._tasks.update_task_status(task_id, TaskStatus.OPEN)
        self._record_step_reverted(wi.id, [task_id])
        _VERIFIED_HEAD.pop(wi.id, None)
        return f"Reverted step {n}."

    def revert_all_steps(self, work_item_id: int) -> str:
        """Revert every active step commit newest to oldest; stop at the first conflict."""
        wi, wt = self._revert_guard(work_item_id)
        tasks = self.work_item_tasks(wi.id)
        commits = list_step_commits(wt)
        if not commits:
            raise ConflictError("No step commits to revert.")
        done = 0
        try:
            for tid, sha in commits:
                self._revert_commit(wt, sha, step_number(tasks, tid))
                self._tasks.update_task_status(tid, TaskStatus.OPEN)
                self._record_step_reverted(wi.id, [tid])
                done += 1
        except ConflictError as exc:
            if done:
                raise ConflictError(f"Reverted {done} step(s), then stopped: {exc}") from exc
            raise
        else:
            # Steps that never produced a commit (e.g. a failed step 4) are reset too: nothing of them remains.
            committed = {tid for tid, _ in commits}
            self._record_step_reverted(wi.id, [t.id for t in tasks if t.id not in committed])
        finally:
            _VERIFIED_HEAD.pop(wi.id, None)
        return f"Reverted {done} step(s)."
