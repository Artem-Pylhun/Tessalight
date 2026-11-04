"""Run orchestration, canonical directory locking, and local redacted trace-event service."""

from __future__ import annotations

import collections
from pathlib import Path
import queue
import sqlite3
import subprocess
import threading
import time
from typing import Any

from app.agents.base import AgentRunRequest, CodingAgentAdapter
from app.config import ConfigError, Settings, expand_configured_path, normalize_working_directory
from app.db import immediate_transaction
from app.models import (
    ActorType,
    ExecutionMode,
    JsonDict,
    Run,
    RunStatus,
    SessionKind,
    SessionStatus,
    TraceEvent,
    TraceEventType,
    WorkflowType,
    WorkItemKind,
    WorkItemStatus,
)
from app.repositories.projects import ProjectRepository
from app.repositories.runs import RunRepository
from app.repositories.sessions import SessionRepository
from app.repositories.work_items import WorkItemRepository
from app.security import redact_secrets, sanitize_payload
from app.services import (
    ConflictError,
    NotFoundError,
    SecurityViolationError,
    ValidationError,
)
from app.services.approvals import ApprovalService
from app.services.context_packer import ContextPacker
from app.services.sessions import SessionService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService

CODING_WORK_ITEM_KINDS = frozenset(
    {WorkItemKind.FEATURE, WorkItemKind.BUG, WorkItemKind.REFACTOR}
)


class RunEventBroadcaster:
    """Thread-safe event pub-sub broadcaster for live SSE run progress."""

    def __init__(self) -> None:
        self._listeners: dict[int, list[queue.Queue[dict[str, Any]]]] = collections.defaultdict(list)
        self._lock = threading.Lock()

    def subscribe(self, run_id: int) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue()
        with self._lock:
            self._listeners[run_id].append(q)
        return q

    def unsubscribe(self, run_id: int, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            if run_id in self._listeners:
                try:
                    self._listeners[run_id].remove(q)
                except ValueError:
                    pass
                if not self._listeners[run_id]:
                    del self._listeners[run_id]

    def broadcast(self, run_id: int, event: dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners.get(run_id, []))
        for q in listeners:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass


GLOBAL_RUN_BROADCASTER = RunEventBroadcaster()


class RunService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        trace_payload_max_bytes: int = 16_384,
        vault_root: Path | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._conn = conn
        self._trace_max_bytes = trace_payload_max_bytes
        self._settings = settings
        resolved_vault = (
            vault_root
            if vault_root is not None
            else (settings.vault_root if settings is not None else None)
        )
        self._projects = ProjectRepository(conn)
        self._work_items = WorkItemRepository(conn)
        self._sessions = SessionRepository(conn)
        self._repo = RunRepository(conn)
        self._approvals = ApprovalService(
            conn,
            max_payload_bytes=trace_payload_max_bytes,
            vault_root=resolved_vault,
        )

    def create_run(
        self,
        *,
        project_id: int,
        workflow_type: WorkflowType | str,
        execution_mode: ExecutionMode | str,
        adapter_name: str = "noop",
        model_name: str = "",
        work_item_id: int | None = None,
        session_id: int | None = None,
        working_directory: str = "",
        prompt_text: str = "",
        start_immediately: bool = False,
    ) -> Run:
        project = self._projects.get_by_id(project_id)
        if project is None:
            raise NotFoundError(f"Project {project_id} does not exist.")

        try:
            resolved_workflow = WorkflowType(str(workflow_type))
        except ValueError as exc:
            raise ValidationError(f"Invalid workflow type: {workflow_type!r}") from exc

        try:
            resolved_mode = ExecutionMode(str(execution_mode))
        except ValueError as exc:
            raise ValidationError(f"Invalid execution mode: {execution_mode!r}") from exc

        if resolved_workflow in (WorkflowType.ASK, WorkflowType.RESEARCH, WorkflowType.PLAN):
            if resolved_mode != ExecutionMode.READ_ONLY:
                raise ValidationError(
                    f"{resolved_workflow} workflows are strictly READ_ONLY; cannot execute with mode {resolved_mode}."
                )

        wi = None
        if work_item_id is not None:
            wi = self._work_items.get_by_id(work_item_id)
            if wi is None or wi.project_id != project_id:
                raise NotFoundError(
                    f"Work item {work_item_id} does not belong to project {project_id}."
                )

        clean_dir = normalize_working_directory(working_directory)
        if resolved_mode == ExecutionMode.WORKSPACE_WRITE:
            if work_item_id is None or wi is None:
                raise ValidationError("WORKSPACE_WRITE runs require a work_item_id.")
            if wi.kind not in CODING_WORK_ITEM_KINDS:
                raise ValidationError(
                    f"WORKSPACE_WRITE runs are restricted to coding work items (feature, bug, refactor); "
                    f"work item {work_item_id} has kind {wi.kind!r}."
                )

            # Ensure isolated worktree if settings are available
            if self._settings is not None:
                wt_svc = WorktreeService(self._conn, self._settings)
                wi = wt_svc.ensure_worktree(wi.id)
                if not clean_dir and wi.worktree_path:
                    clean_dir = normalize_working_directory(wi.worktree_path)

            if not clean_dir:
                raise ValidationError("WORKSPACE_WRITE runs require an isolated working_directory.")

            try:
                code_root = self._settings.code_root if self._settings is not None else None
                repo_path = expand_configured_path(project.repo_path, code_root=code_root).resolve()
                cand_path = Path(clean_dir).resolve()
                if cand_path == repo_path or cand_path.is_relative_to(repo_path):
                    raise SecurityViolationError(
                        "Agent working directory must strictly be an isolated worktree outside the primary repository checkout."
                    )
            except ConfigError:
                pass

        if session_id is not None:
            sess = self._sessions.get_by_id(session_id)
            if sess is None or sess.project_id != project_id:
                raise NotFoundError(
                    f"Session {session_id} does not belong to project {project_id}."
                )
        elif (
            (resolved_mode == ExecutionMode.WORKSPACE_WRITE or resolved_workflow == WorkflowType.CONTINUE)
            and work_item_id is not None
        ):
            active_coding = self._sessions.get_active_coding_for_work_item(work_item_id)
            if active_coding is not None:
                session_id = active_coding.id
            else:
                paused_row = self._conn.execute(
                    """
                    SELECT id FROM agent_sessions
                    WHERE work_item_id = ? AND session_kind = 'CODING' AND status = 'PAUSED'
                    ORDER BY id DESC LIMIT 1
                    """,
                    (work_item_id,),
                ).fetchone()
                if paused_row is not None:
                    session_id = int(paused_row["id"])

        safe_prompt, _ = redact_secrets(prompt_text)
        initial_status = RunStatus.RUNNING if start_immediately else RunStatus.QUEUED

        try:
            with immediate_transaction(self._conn):
                if (
                    initial_status == RunStatus.RUNNING
                    and resolved_mode == ExecutionMode.WORKSPACE_WRITE
                ):
                    self._check_no_conflicting_write_run(
                        work_item_id=work_item_id,
                        working_directory=clean_dir,
                    )
                return self._repo.create(
                    project_id=project_id,
                    work_item_id=work_item_id,
                    session_id=session_id,
                    workflow_type=resolved_workflow,
                    execution_mode=resolved_mode,
                    adapter_name=adapter_name.strip() or "noop",
                    model_name=model_name.strip(),
                    working_directory=clean_dir,
                    prompt_text=safe_prompt,
                    status=initial_status,
                )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                "Another active WORKSPACE_WRITE run already targets this work item or directory."
            ) from exc

    def _check_no_conflicting_write_run(
        self,
        *,
        work_item_id: int | None,
        working_directory: str,
        exclude_run_id: int | None = None,
    ) -> None:
        if work_item_id is not None:
            row = self._conn.execute(
                """
                SELECT id FROM runs
                WHERE execution_mode = 'WORKSPACE_WRITE'
                  AND status = 'RUNNING'
                  AND work_item_id = ?
                  AND (? IS NULL OR id != ?)
                LIMIT 1
                """,
                (work_item_id, exclude_run_id, exclude_run_id),
            ).fetchone()
            if row is not None:
                raise ConflictError(
                    f"Work item {work_item_id} already has active WORKSPACE_WRITE run {row['id']}."
                )

        normalized_dir = normalize_working_directory(working_directory)
        if normalized_dir:
            row = self._conn.execute(
                """
                SELECT id FROM runs
                WHERE execution_mode = 'WORKSPACE_WRITE'
                  AND status = 'RUNNING'
                  AND working_directory = ?
                  AND (? IS NULL OR id != ?)
                LIMIT 1
                """,
                (normalized_dir, exclude_run_id, exclude_run_id),
            ).fetchone()
            if row is not None:
                raise ConflictError(
                    f"Working directory {normalized_dir!r} already has active WORKSPACE_WRITE run {row['id']}."
                )

    def start_run(self, run_id: int) -> Run:
        run = self.get_run(run_id)
        if run.status != RunStatus.QUEUED:
            raise ConflictError(f"Only QUEUED runs can be started (current: {run.status}).")
        try:
            with immediate_transaction(self._conn):
                if run.execution_mode == ExecutionMode.WORKSPACE_WRITE:
                    self._check_no_conflicting_write_run(
                        work_item_id=run.work_item_id,
                        working_directory=run.working_directory,
                        exclude_run_id=run.id,
                    )
                started = self._repo.mark_running(run.id)
                assert started is not None
                GLOBAL_RUN_BROADCASTER.broadcast(
                    run.id, {"type": "status", "run_id": run.id, "status": str(started.status)}
                )
                return started
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                "Another active WORKSPACE_WRITE run already targets this work item or directory."
            ) from exc

    def record_trace(
        self,
        run_id: int,
        event_type: TraceEventType | str,
        payload: Any,
    ) -> TraceEvent:
        self.get_run(run_id)
        try:
            resolved_type = TraceEventType(str(event_type))
        except ValueError as exc:
            raise ValidationError(f"Invalid trace event type: {event_type!r}") from exc

        payload_json, was_redacted, was_truncated = sanitize_payload(
            payload,
            max_bytes=self._trace_max_bytes,
        )
        te = self._repo.append_trace_event(
            run_id=run_id,
            event_type=resolved_type,
            payload_json=payload_json,
            redacted=was_redacted,
            truncated=was_truncated,
        )
        GLOBAL_RUN_BROADCASTER.broadcast(
            run_id,
            {
                "type": "trace",
                "run_id": run_id,
                "event": {
                    "id": te.id,
                    "seq": te.seq,
                    "event_type": str(te.event_type),
                    "payload_json": te.payload_json,
                    "redacted": te.redacted,
                    "truncated": te.truncated,
                    "created_at": te.created_at,
                },
            },
        )
        return te

    def execute_with_adapter(
        self,
        run_id: int,
        adapter: CodingAgentAdapter,
        *,
        context_pack: JsonDict | None = None,
    ) -> Run:
        run = self.get_run(run_id)
        if run.status == RunStatus.QUEUED:
            run = self.start_run(run_id)
        elif run.status != RunStatus.RUNNING:
            raise ConflictError(f"Cannot execute run {run_id} in status {run.status}.")

        start_ns = time.perf_counter_ns()
        try:
            native_session_id: str | None = None
            if run.session_id is not None:
                session = self._sessions.get_by_id(run.session_id)
                if session is not None:
                    native_session_id = session.native_session_id

            resolved_pack = context_pack
            if resolved_pack is None:
                if self._settings is not None:
                    resolved_pack = ContextPacker(self._conn, self._settings).build_context_pack(
                        run.project_id,
                        work_item_id=run.work_item_id,
                    )
                else:
                    resolved_pack = {"project_id": run.project_id, "workflow": str(run.workflow_type)}

            self.record_trace(
                run.id,
                TraceEventType.CONTEXT_PACK,
                resolved_pack,
            )

            pre_git_status: str | None = None
            if run.execution_mode == ExecutionMode.READ_ONLY and run.working_directory:
                try:
                    proc = subprocess.run(
                        ["git", "status", "--porcelain"],
                        cwd=run.working_directory,
                        capture_output=True,
                        text=True,
                        shell=False,
                        check=False,
                    )
                    if proc.returncode == 0:
                        pre_git_status = proc.stdout
                except OSError:
                    pass

            result = adapter.execute(
                AgentRunRequest(
                    project_id=run.project_id,
                    work_item_id=run.work_item_id,
                    workflow_type=run.workflow_type,
                    execution_mode=run.execution_mode,
                    working_directory=run.working_directory,
                    prompt_text=run.prompt_text,
                    native_session_id=native_session_id,
                    context_pack=resolved_pack,
                )
            )

            if run.execution_mode == ExecutionMode.READ_ONLY and pre_git_status is not None:
                try:
                    post_proc = subprocess.run(
                        ["git", "status", "--porcelain"],
                        cwd=run.working_directory,
                        capture_output=True,
                        text=True,
                        shell=False,
                        check=False,
                    )
                    if post_proc.returncode == 0 and post_proc.stdout != pre_git_status:
                        self.record_trace(
                            run.id,
                            TraceEventType.GUARDRAIL,
                            {
                                "violation": "Read-only run modified repository files unexpectedly.",
                                "dirty_status": post_proc.stdout[:1000],
                            },
                        )
                        raise SecurityViolationError(
                            "Read-only run modified repository files unexpectedly."
                        )
                except OSError:
                    pass

            duration_ms = max(0, (time.perf_counter_ns() - start_ns) // 1_000_000)

            with immediate_transaction(self._conn):
                for msg in result.assistant_messages:
                    self.record_trace(run.id, TraceEventType.ASSISTANT_TEXT, {"text": msg})

                for question in result.questions:
                    self.record_trace(run.id, TraceEventType.QUESTION, {"question": question})

                for proposal in result.proposals:
                    approval = self._approvals.propose(
                        project_id=run.project_id,
                        work_item_id=run.work_item_id,
                        run_id=run.id,
                        proposal_type=proposal.proposal_type,
                        payload=proposal.payload,
                    )
                    self.record_trace(
                        run.id,
                        TraceEventType.PROPOSAL,
                        {
                            "approval_id": approval.id,
                            "proposal_type": str(proposal.proposal_type),
                        },
                    )

                mcp_question_rows = self._conn.execute(
                    "SELECT payload_json FROM trace_events WHERE run_id = ? AND event_type = ? ORDER BY seq ASC",
                    (run.id, str(TraceEventType.QUESTION)),
                ).fetchall()
                all_questions = list(result.questions)
                if not all_questions and mcp_question_rows:
                    import json as _json
                    for qrow in mcp_question_rows:
                        try:
                            qdata = _json.loads(str(qrow["payload_json"]))
                            if isinstance(qdata, dict) and qdata.get("question"):
                                all_questions.append(str(qdata["question"]))
                        except Exception:
                            all_questions.append("Clarification requested via MCP")

                if all_questions:
                    final_status = RunStatus.PAUSED_ON_USER
                    if run.session_id is not None:
                        session = self._sessions.get_by_id(run.session_id)
                        if session is not None:
                            self._sessions.update_status(
                                session.id,
                                SessionStatus.PAUSED,
                                native_session_id=result.native_session_id or session.native_session_id,
                            )
                    if run.work_item_id is not None:
                        wi = self._work_items.get_by_id(run.work_item_id)
                        if wi is not None and wi.status == WorkItemStatus.IN_PROGRESS:
                            WorkItemService(self._conn).transition_status(
                                wi.id,
                                WorkItemStatus.BLOCKED_ON_USER,
                                actor=ActorType.AGENT,
                                reason=f"Agent asked: {all_questions[0]}",
                            )
                else:
                    final_status = RunStatus.COMPLETED
                    if run.session_id is not None and result.native_session_id:
                        session = self._sessions.get_by_id(run.session_id)
                        if session is not None:
                            self._sessions.update_status(
                                session.id,
                                session.status,
                                native_session_id=result.native_session_id,
                            )
                    # Auto-complete task if this run was executing a specific task
                    import re
                    task_match = re.search(r"Execute Task #(\d+):", run.prompt_text or "")
                    if task_match:
                        try:
                            tid = int(task_match.group(1))
                            from app.services.tasks import TaskService
                            task_svc = TaskService(self._conn)
                            task_svc.update_task_status(tid, TaskStatus.DONE)
                            if run.work_item_id:
                                from app.services.work_items import WorkItemService
                                from app.services.git_info import run_git
                                wi_obj = WorkItemService(self._conn).get_work_item(run.work_item_id)
                                if wi_obj.worktree_path and Path(wi_obj.worktree_path).exists():
                                    wt_p = Path(wi_obj.worktree_path)
                                    st_res = run_git(wt_p, ["status", "--porcelain"])
                                    if st_res.returncode == 0 and st_res.stdout.strip():
                                        run_git(wt_p, ["add", "-A"])
                                        t_item = task_svc.get_task(tid)
                                        t_name = t_item.title if t_item else f"Step #{tid}"
                                        run_git(wt_p, ["commit", "-m", f"Task #{tid}: {t_name}"])
                        except Exception:
                            pass
                    elif run.work_item_id:
                        try:
                            from app.services.tasks import TaskService
                            task_svc = TaskService(self._conn)
                            for t in task_svc.list_tasks(run.project_id, work_item_id=run.work_item_id):
                                if str(t.status) != "DONE":
                                    task_svc.update_task_status(t.id, TaskStatus.DONE)
                            from app.services.work_items import WorkItemService
                            from app.services.git_info import run_git
                            wi_obj = WorkItemService(self._conn).get_work_item(run.work_item_id)
                            if wi_obj.worktree_path and Path(wi_obj.worktree_path).exists():
                                wt_p = Path(wi_obj.worktree_path)
                                st_res = run_git(wt_p, ["status", "--porcelain"])
                                if st_res.returncode == 0 and st_res.stdout.strip():
                                    run_git(wt_p, ["add", "-A"])
                                    run_git(wt_p, ["commit", "-m", f"Step: {run.prompt_text[:60] if run.prompt_text else 'Update'}"])
                        except Exception:
                            pass

                safe_summary, _ = redact_secrets(result.summary_text)
                completed = self._repo.finalize(
                    run.id,
                    status=final_status,
                    summary_text=safe_summary,
                    model_name=result.model_name or None,
                    prompt_tokens=result.prompt_tokens,
                    completion_tokens=result.completion_tokens,
                    duration_ms=duration_ms,
                )
                assert completed is not None
                GLOBAL_RUN_BROADCASTER.broadcast(
                    run.id,
                    {"type": "status", "run_id": run.id, "status": str(final_status)},
                )
                return completed
        except Exception as exc:
            duration_ms = max(0, (time.perf_counter_ns() - start_ns) // 1_000_000)
            err_msg, _ = redact_secrets(str(exc))
            if isinstance(exc, SecurityViolationError):
                self.record_trace(
                    run.id,
                    TraceEventType.GUARDRAIL,
                    {"blocked": err_msg},
                )
            self.record_trace(run.id, TraceEventType.ERROR, {"error": err_msg})
            # Reset running tasks back to OPEN on failure
            import re
            task_match = re.search(r"Execute Task #(\d+):", run.prompt_text or "")
            if task_match:
                try:
                    tid = int(task_match.group(1))
                    from app.services.tasks import TaskService
                    TaskService(self._conn).update_task_status(tid, TaskStatus.OPEN)
                except Exception:
                    pass
            elif run.work_item_id:
                try:
                    from app.services.tasks import TaskService
                    for t in TaskService(self._conn).list_tasks(run.project_id, work_item_id=run.work_item_id, status=TaskStatus.IN_PROGRESS):
                        TaskService(self._conn).update_task_status(t.id, TaskStatus.OPEN)
                except Exception:
                    pass
            failed = self._repo.finalize(
                run.id,
                status=RunStatus.FAILED,
                duration_ms=duration_ms,
                error_message=err_msg,
            )
            assert failed is not None
            GLOBAL_RUN_BROADCASTER.broadcast(
                run.id,
                {"type": "status", "run_id": run.id, "status": str(RunStatus.FAILED)},
            )
            return failed

    def submit_answer_and_resume(
        self,
        run_id: int,
        answer_text: str,
        *,
        adapter: CodingAgentAdapter | None = None,
    ) -> Run:
        """Process user answer, unblock work item, resume session, and run next turn on same session."""
        run = self.get_run(run_id)
        if run.status != RunStatus.PAUSED_ON_USER:
            raise ConflictError(
                f"Cannot submit answer for run {run_id} in status {run.status} (expected PAUSED_ON_USER)."
            )

        clean_answer = answer_text.strip()
        if not clean_answer:
            raise ValidationError("Answer text cannot be empty.")

        safe_answer, _ = redact_secrets(clean_answer)

        with immediate_transaction(self._conn):
            self.record_trace(
                run.id,
                TraceEventType.ASSISTANT_TEXT,
                {"user_answer": safe_answer},
            )

            if run.work_item_id is not None:
                wi = self._work_items.get_by_id(run.work_item_id)
                if wi is not None and wi.status == WorkItemStatus.BLOCKED_ON_USER:
                    WorkItemService(self._conn).transition_status(
                        wi.id,
                        WorkItemStatus.IN_PROGRESS,
                        actor=ActorType.HUMAN,
                        reason="Human answered agent question",
                    )

            if run.session_id is not None:
                session = self._sessions.get_by_id(run.session_id)
                if session is not None and session.status == SessionStatus.PAUSED:
                    self._sessions.update_status(
                        session.id,
                        SessionStatus.ACTIVE,
                    )

            resumed_run = self._repo.create(
                project_id=run.project_id,
                work_item_id=run.work_item_id,
                session_id=run.session_id,
                workflow_type=WorkflowType.CONTINUE,
                execution_mode=run.execution_mode,
                adapter_name=run.adapter_name,
                model_name=run.model_name,
                working_directory=run.working_directory,
                prompt_text=f"User answer: {safe_answer}",
                status=RunStatus.RUNNING if adapter is not None else RunStatus.QUEUED,
            )

        if adapter is not None:
            return self.execute_with_adapter(resumed_run.id, adapter)
        return resumed_run

    def cancel_run(self, run_id: int) -> Run:
        run = self.get_run(run_id)
        if run.status in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED):
            raise ConflictError(f"Run {run_id} is already in terminal state {run.status}.")
        cancelled = self._repo.finalize(run.id, status=RunStatus.CANCELLED)
        assert cancelled is not None
        GLOBAL_RUN_BROADCASTER.broadcast(
            run.id,
            {"type": "status", "run_id": run.id, "status": str(RunStatus.CANCELLED)},
        )
        return cancelled

    def recover_stale_runs(self) -> list[Run]:
        """Detect stale RUNNING runs from interrupted processes, log guardrail, and mark FAILED."""
        recovered: list[Run] = []
        with immediate_transaction(self._conn):
            rows = self._conn.execute(
                "SELECT id FROM runs WHERE status = 'RUNNING'"
            ).fetchall()
            for r in rows:
                run_id = int(r["id"])
                msg = "Interrupted by server restart: run marked as FAILED during startup recovery."
                self.record_trace(
                    run_id,
                    TraceEventType.GUARDRAIL,
                    {"event": "restart_recovery", "detail": msg},
                )
                self.record_trace(
                    run_id,
                    TraceEventType.ERROR,
                    {"error": msg},
                )
                finalized = self._repo.finalize(
                    run_id,
                    status=RunStatus.FAILED,
                    error_message=msg,
                )
                if finalized is not None:
                    GLOBAL_RUN_BROADCASTER.broadcast(
                        run_id,
                        {"type": "status", "run_id": run_id, "status": str(RunStatus.FAILED)},
                    )
                    recovered.append(finalized)
        return recovered

    def get_run(self, run_id: int) -> Run:
        run = self._repo.get_by_id(run_id)
        if run is None:
            raise NotFoundError(f"Run {run_id} not found.")
        return run

    def list_runs(self, project_id: int, *, limit: int = 50) -> list[Run]:
        return self._repo.list_by_project(project_id, limit=limit)

    def list_traces(self, run_id: int) -> list[TraceEvent]:
        self.get_run(run_id)
        return self._repo.list_trace_events(run_id)
