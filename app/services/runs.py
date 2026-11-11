"""Run orchestration, canonical directory locking, and local redacted trace-event service."""

from __future__ import annotations

import collections
from pathlib import Path
import queue
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

from app.agents.base import AgentRunRequest, CodingAgentAdapter
from app.config import ConfigError, Settings, expand_configured_path, normalize_working_directory
from app.db import immediate_transaction
from app.models import (
    ActorType,
    ExecutionMode,
    JsonDict,
    ProposalType,
    Run,
    RunStatus,
    SessionKind,
    SessionStatus,
    TaskStatus,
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
from app.services.git_hygiene import stage_changes_excluding_junk
from app.services.git_info import run_git
from app.services.sessions import SessionService
from app.services.text_tool_calls import TextToolCallApplier, text_tool_calls_enabled
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService

CODING_WORK_ITEM_KINDS = frozenset(
    {WorkItemKind.FEATURE, WorkItemKind.BUG, WorkItemKind.REFACTOR}
)

_TRANSIENT_ERROR_SUBSTRINGS: tuple[str, ...] = (
    "connection refused",
    "timed out",
    "timeout",
    "503",
    "502",
    "504",
    "eof",
    "empty output",
    "temporarily unavailable",
    "connection reset",
)


def is_transient_error(exc: BaseException) -> bool:
    """Return True if exc is a transient infrastructure/timeout error eligible for bounded retry."""
    if isinstance(
        exc,
        (SecurityViolationError, ValidationError, ConflictError, NotFoundError),
    ):
        return False
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired, ConnectionError)):
        return True
    msg = str(exc).lower()
    return any(sub in msg for sub in _TRANSIENT_ERROR_SUBSTRINGS)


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

from app.services.live_output import GLOBAL_LIVE_OUTPUT  # noqa: E402  (imports broadcaster lazily)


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
        task_id: int | None = None,
        session_id: int | None = None,
        working_directory: str = "",
        prompt_text: str = "",
        start_immediately: bool = False,
        max_attempts: int = 1,
        idempotency_key: str | None = None,
    ) -> Run:
        project = self._projects.get_by_id(project_id)
        if project is None:
            raise NotFoundError(f"Project {project_id} does not exist.")

        clean_idem = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
        if clean_idem is not None:
            existing_idem = self._repo.get_by_idempotency_key(project_id, clean_idem)
            if existing_idem is not None:
                return existing_idem

        try:
            resolved_workflow = WorkflowType(str(workflow_type))
        except ValueError as exc:
            raise ValidationError(f"Invalid workflow type: {workflow_type!r}") from exc

        try:
            resolved_mode = ExecutionMode(str(execution_mode))
        except ValueError as exc:
            raise ValidationError(f"Invalid execution mode: {execution_mode!r}") from exc

        if resolved_workflow in (
            WorkflowType.ASK,
            WorkflowType.RESEARCH,
            WorkflowType.PLAN,
            WorkflowType.REPLAN,
            WorkflowType.REVIEW,
        ):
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
                    task_id=task_id,
                    session_id=session_id,
                    workflow_type=resolved_workflow,
                    execution_mode=resolved_mode,
                    adapter_name=(adapter_name or "").strip() or "noop",
                    model_name=(model_name or "").strip(),
                    working_directory=clean_dir,
                    prompt_text=safe_prompt,
                    status=initial_status,
                    max_attempts=max(1, int(max_attempts)),
                    idempotency_key=clean_idem,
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

    def _apply_text_tool_calls(self, run: Run, result: Any) -> str:
        """Apply printed write/edit tool calls from the final assistant text; trace each; return a summary note."""
        text = "\n".join(result.assistant_messages or []) or (result.summary_text or "")
        if '"arguments"' not in text and '"parameters"' not in text:
            return ""
        try:
            outcomes = TextToolCallApplier(run.working_directory).apply_text(text)
        except Exception:
            return ""
        applied: list[str] = []
        for oc in outcomes:
            if oc.reason == "ignored":
                continue
            self.record_trace(
                run.id,
                TraceEventType.TOOL_RESULT,
                {
                    "text": "\n[TOOL_RESULT] " + oc.message() + "\n",
                    "tool": oc.tool,
                    "path": oc.path,
                    "applied": oc.applied,
                    "reason": oc.reason,
                },
            )
            if oc.applied and oc.path not in applied:
                applied.append(oc.path)
        return ("Applied text tool calls: " + ", ".join(applied)) if applied else ""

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
        retry_backoff_base_seconds: float = 0.02,
        chain_adapter_factory: Callable[[Run], CodingAgentAdapter] | None = None,
    ) -> Run:
        """Execute a run, then advance the Implement step chain (the single chain hook).

        ``chain_adapter_factory`` is only passed by synchronous callers (no background worker); it lets
        the hook run the next step inline. With a worker, the next step is simply left QUEUED.
        """
        finished = self._execute_inner(
            run_id,
            adapter,
            context_pack=context_pack,
            retry_backoff_base_seconds=retry_backoff_base_seconds,
        )
        self._advance_chain(finished, chain_adapter_factory)
        return finished

    def _advance_chain(
        self,
        run: Run,
        factory: Callable[[Run], CodingAgentAdapter] | None,
    ) -> None:
        from app.services.step_chain import CHAIN_MARKER, StepChainService, task_id_for_run

        if (
            self._settings is None
            or run.status != RunStatus.COMPLETED
            or run.execution_mode != ExecutionMode.WORKSPACE_WRITE
            or run.work_item_id is None
            or CHAIN_MARKER not in (run.prompt_text or "")
            or task_id_for_run(run) is None
        ):
            return
        try:
            StepChainService(self._conn, self._settings).advance(self, run, factory)
        except Exception:
            import traceback

            traceback.print_exc()

    def _execute_inner(
        self,
        run_id: int,
        adapter: CodingAgentAdapter,
        *,
        context_pack: JsonDict | None = None,
        retry_backoff_base_seconds: float = 0.02,
    ) -> Run:
        import os

        run = self.get_run(run_id)
        if run.status == RunStatus.QUEUED:
            run = self.start_run(run_id)
        elif run.status != RunStatus.RUNNING:
            raise ConflictError(f"Cannot execute run {run_id} in status {run.status}.")

        lease_owner = f"pid:{os.getpid()}"
        self._repo.update_heartbeat(run.id, attempt=1, lease_owner=lease_owner)

        from app.services.telemetry import TelemetryService, estimate_cost_usd
        telemetry = TelemetryService(self._conn)
        trace_id = telemetry.trace_id_for_run(run.project_id, run.work_item_id, run.id)

        start_ns = time.perf_counter_ns()
        try:
            with telemetry.start_span(
                run_id=run.id,
                trace_id=trace_id,
                name="agent.run",
                work_item_id=run.work_item_id,
                kind="SERVER",
                attributes={
                    "gen_ai.system": run.adapter_name,
                    "tessella.workflow_type": str(run.workflow_type),
                    "tessella.execution_mode": str(run.execution_mode),
                    "tessella.run_id": run.id,
                },
            ) as root_span:
                root_span_id = str(root_span["span_id"])

                native_session_id: str | None = None
                if run.session_id is not None:
                    session = self._sessions.get_by_id(run.session_id)
                    if session is not None:
                        native_session_id = session.native_session_id

                with telemetry.start_span(
                    run_id=run.id,
                    trace_id=trace_id,
                    parent_span_id=root_span_id,
                    name="context.pack",
                    work_item_id=run.work_item_id,
                ) as ctx_span:
                    resolved_pack = context_pack
                    if resolved_pack is None:
                        if self._settings is not None:
                            resolved_pack = ContextPacker(self._conn, self._settings).build_context_pack(
                                run.project_id,
                                work_item_id=run.work_item_id,
                                query_text=run.prompt_text or "",
                            )
                        else:
                            resolved_pack = {"project_id": run.project_id, "workflow": str(run.workflow_type)}
                    ctx_span["attributes"]["tessella.has_work_item"] = bool(run.work_item_id)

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
                            encoding="utf-8",
                            errors="replace",
                            shell=False,
                            check=False,
                        )
                        if proc.returncode == 0:
                            pre_git_status = proc.stdout
                    except OSError:
                        pass

                from app.services.step_chain import (
                    IMPLEMENT_MARKER,
                    VERIFY_MARKER,
                    TOOL_CALL_HINT,
                    detect_text_tool_calls,
                    step_number,
                    task_id_for_run,
                    worktree_snapshot,
                )

                is_resume_run = (run.prompt_text or "").startswith("User answer:")
                pre_snap: str | None = None
                if (
                    run.execution_mode == ExecutionMode.WORKSPACE_WRITE
                    and run.working_directory
                    and not is_resume_run
                ):
                    pre_snap = worktree_snapshot(run.working_directory)

                max_attempts = max(1, int(run.max_attempts))
                result = None
                with telemetry.start_span(
                    run_id=run.id,
                    trace_id=trace_id,
                    parent_span_id=root_span_id,
                    name="adapter.execute",
                    work_item_id=run.work_item_id,
                    kind="CLIENT",
                    attributes={"gen_ai.system": run.adapter_name},
                ) as exec_span:
                    for attempt in range(1, max_attempts + 1):
                        self._repo.update_heartbeat(run.id, attempt=attempt, lease_owner=lease_owner)
                        try:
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
                                    output_sink=GLOBAL_LIVE_OUTPUT.sink_for(run.id),
                                )
                            )
                            exec_span["attributes"]["tessella.attempts_used"] = attempt
                            break
                        except Exception as attempt_exc:
                            if self.get_run(run.id).status == RunStatus.CANCELLED:
                                return self.get_run(run.id)
                            if attempt < max_attempts and is_transient_error(attempt_exc):
                                safe_retry_err, _ = redact_secrets(str(attempt_exc))
                                self.record_trace(
                                    run.id,
                                    TraceEventType.GUARDRAIL,
                                    {
                                        "event": "transient_retry",
                                        "attempt": attempt,
                                        "max_attempts": max_attempts,
                                        "error": safe_retry_err,
                                    },
                                )
                                if retry_backoff_base_seconds > 0:
                                    time.sleep(min(retry_backoff_base_seconds * (2 ** (attempt - 1)), 2.0))
                                continue
                            raise
                    assert result is not None
                    exec_span["attributes"]["gen_ai.request.model"] = result.model_name or run.model_name or "default"
                    exec_span["attributes"]["gen_ai.usage.input_tokens"] = result.prompt_tokens or 0
                    exec_span["attributes"]["gen_ai.usage.output_tokens"] = result.completion_tokens or 0
                    exec_span["attributes"]["gen_ai.cost.estimated_usd"] = (
                        round(float(result.cost_usd), 6)
                        if getattr(result, "cost_usd", None) is not None
                        else estimate_cost_usd(
                            run.adapter_name,
                            result.model_name or run.model_name,
                            result.prompt_tokens,
                            result.completion_tokens,
                        )
                    )
                root_span["attributes"]["gen_ai.request.model"] = result.model_name or run.model_name or "default"
                root_span["attributes"]["gen_ai.usage.input_tokens"] = result.prompt_tokens or 0
                root_span["attributes"]["gen_ai.usage.output_tokens"] = result.completion_tokens or 0

            if run.execution_mode == ExecutionMode.READ_ONLY and pre_git_status is not None:
                try:
                    post_proc = subprocess.run(
                        ["git", "status", "--porcelain"],
                        cwd=run.working_directory,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        shell=False,
                        check=False,
                    )
                    if post_proc.returncode == 0 and post_proc.stdout != pre_git_status:
                        dirty_out = post_proc.stdout[:1000]
                        # Roll back unauthorized modifications in READ_ONLY mode
                        try:
                            import shutil
                            wt_dir = Path(run.working_directory).resolve()
                            run_git(wt_dir, ["checkout", "--", "."])
                            pre_lines = set(pre_git_status.splitlines())
                            for sline in post_proc.stdout.splitlines():
                                if sline not in pre_lines and sline.startswith("?? "):
                                    rel_untracked = sline[3:].strip().strip('"')
                                    target_p = (wt_dir / rel_untracked).resolve()
                                    if target_p.is_relative_to(wt_dir) and target_p.exists():
                                        if target_p.is_dir():
                                            shutil.rmtree(target_p, ignore_errors=True)
                                        else:
                                            target_p.unlink(missing_ok=True)
                        except Exception:
                            pass
                        self.record_trace(
                            run.id,
                            TraceEventType.GUARDRAIL,
                            {
                                "violation": "Read-only run modified repository files unexpectedly.",
                                "rolled_back": True,
                                "dirty_status": dirty_out,
                            },
                        )
                        raise SecurityViolationError(
                            "Read-only run modified repository files unexpectedly."
                        )
                except OSError:
                    pass

            duration_ms = max(0, (time.perf_counter_ns() - start_ns) // 1_000_000)

            with immediate_transaction(self._conn):
                existing_proposals = self._approvals.list_approvals(run.project_id)
                has_run_plan = any(
                    a.run_id == run.id and str(a.proposal_type) == str(ProposalType.PROPOSE_PLAN)
                    for a in existing_proposals
                )

                for msg in result.assistant_messages:
                    self.record_trace(run.id, TraceEventType.ASSISTANT_TEXT, {"text": msg})

                for question in result.questions:
                    self.record_trace(run.id, TraceEventType.QUESTION, {"question": question})

                for proposal in result.proposals:
                    if str(proposal.proposal_type) == str(ProposalType.PROPOSE_PLAN) and has_run_plan:
                        continue
                    approval = self._approvals.propose(
                        project_id=run.project_id,
                        work_item_id=run.work_item_id,
                        run_id=run.id,
                        proposal_type=proposal.proposal_type,
                        payload=proposal.payload,
                    )
                    if str(proposal.proposal_type) == str(ProposalType.PROPOSE_PLAN):
                        has_run_plan = True
                    self.record_trace(
                        run.id,
                        TraceEventType.PROPOSAL,
                        {
                            "approval_id": approval.id,
                            "proposal_type": str(proposal.proposal_type),
                        },
                    )

                # Fallback for PLAN workflow: if neither MCP nor adapter parsed a propose_plan, extract markdown steps
                if str(run.workflow_type) == str(WorkflowType.PLAN) and not has_run_plan:
                    from app.agents.hermes import _extract_markdown_plan_steps
                    combined_out = "\n".join(result.assistant_messages) or result.summary_text or ""
                    md_title, md_steps = _extract_markdown_plan_steps(combined_out)
                    if md_steps:
                        try:
                            approval = self._approvals.propose(
                                project_id=run.project_id,
                                work_item_id=run.work_item_id,
                                run_id=run.id,
                                proposal_type=ProposalType.PROPOSE_PLAN,
                                payload={
                                    "title": md_title,
                                    "description": "Extracted from agent plan output",
                                    "steps": md_steps,
                                },
                            )
                            self.record_trace(
                                run.id,
                                TraceEventType.PROPOSAL,
                                {
                                    "approval_id": approval.id,
                                    "proposal_type": str(ProposalType.PROPOSE_PLAN),
                                },
                            )
                        except Exception:
                            pass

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

                text_apply_note = ""
                failure_message: str | None = None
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
                    # Auto-complete task ONLY if this WORKSPACE_WRITE run was executing a specific task
                    resolved_task_id = task_id_for_run(run)

                    # Local models often PRINT write/edit tool calls instead of running them: apply those
                    # deterministically (path-jailed to the worktree) before the no-change check.
                    if (
                        run.execution_mode == ExecutionMode.WORKSPACE_WRITE
                        and run.working_directory
                        and not is_resume_run
                        and text_tool_calls_enabled(self._settings, run.adapter_name)
                    ):
                        text_apply_note = self._apply_text_tool_calls(run, result)

                    # A step / implement write run that changed nothing is a failure, not a success.
                    if (
                        pre_snap is not None
                        and run.execution_mode == ExecutionMode.WORKSPACE_WRITE
                        and (resolved_task_id is not None or IMPLEMENT_MARKER in (run.prompt_text or ""))
                    ):
                        post_snap = worktree_snapshot(run.working_directory)
                        if post_snap is not None and post_snap == pre_snap:
                            if resolved_task_id is not None:
                                siblings = TaskService(self._conn).list_tasks(
                                    run.project_id, work_item_id=run.work_item_id
                                )
                                siblings = sorted(siblings, key=lambda t: t.id)
                                failure_message = (
                                    f"Agent made no changes for step "
                                    f"{step_number(siblings, resolved_task_id)}."
                                )
                            else:
                                failure_message = "Agent made no changes."
                            out_text = "\n".join(result.assistant_messages) + "\n" + (result.summary_text or "")
                            if detect_text_tool_calls(out_text):
                                failure_message += " " + TOOL_CALL_HINT
                            final_status = RunStatus.FAILED
                            self.record_trace(run.id, TraceEventType.ERROR, {"error": failure_message})
                            if resolved_task_id is not None:
                                try:
                                    TaskService(self._conn).update_task_status(
                                        resolved_task_id, TaskStatus.OPEN
                                    )
                                except Exception:
                                    pass

                    if failure_message is not None:
                        pass
                    elif (
                        resolved_task_id is not None
                        and run.execution_mode == ExecutionMode.WORKSPACE_WRITE
                    ):
                        try:
                            task_svc = TaskService(self._conn)
                            task_svc.update_task_status(resolved_task_id, TaskStatus.DONE)
                            if run.work_item_id:
                                wi_obj = WorkItemService(self._conn).get_work_item(run.work_item_id)
                                if wi_obj.worktree_path and Path(wi_obj.worktree_path).exists():
                                    wt_p = Path(wi_obj.worktree_path)
                                    st_res = run_git(wt_p, ["status", "--porcelain"])
                                    if st_res.returncode == 0 and st_res.stdout.strip():
                                        stage_changes_excluding_junk(wt_p)
                                        t_item = task_svc.get_task(resolved_task_id)
                                        t_name = t_item.title if t_item else f"Step #{resolved_task_id}"
                                        commit_res = run_git(
                                            wt_p, ["commit", "-m", f"Task #{resolved_task_id}: {t_name}"]
                                        )
                                        # Verify the committed step (tests + destructive-change guard). The commit
                                        # is kept so it can be inspected or reverted; the task is reopened.
                                        if (
                                            commit_res.returncode == 0
                                            and self._settings is not None
                                            and VERIFY_MARKER in (run.prompt_text or "")
                                        ):
                                            from app.services.step_chain import StepChainService

                                            chain_svc = StepChainService(self._conn, self._settings)
                                            verify_msg = chain_svc.verify_step(
                                                run.work_item_id, resolved_task_id
                                            )
                                            if chain_svc.setup_warning:
                                                safe_warn, _ = redact_secrets(chain_svc.setup_warning)
                                                self.record_trace(
                                                    run.id,
                                                    TraceEventType.GUARDRAIL,
                                                    {"event": "tests_skipped", "warning": safe_warn},
                                                )
                                            if verify_msg:
                                                verify_msg, _ = redact_secrets(verify_msg)
                                                task_svc.update_task_status(resolved_task_id, TaskStatus.OPEN)
                                                failure_message = verify_msg
                                                final_status = RunStatus.FAILED
                                                self.record_trace(
                                                    run.id, TraceEventType.ERROR, {"error": verify_msg}
                                                )
                        except Exception:
                            pass
                    elif (
                        run.work_item_id
                        and run.execution_mode == ExecutionMode.WORKSPACE_WRITE
                    ):
                        try:
                            wi_obj = WorkItemService(self._conn).get_work_item(run.work_item_id)
                            if wi_obj.worktree_path and Path(wi_obj.worktree_path).exists():
                                wt_p = Path(wi_obj.worktree_path)
                                st_res = run_git(wt_p, ["status", "--porcelain"])
                                if st_res.returncode == 0 and st_res.stdout.strip():
                                    stage_changes_excluding_junk(wt_p)
                                    run_git(wt_p, ["commit", "-m", f"Step: {run.prompt_text[:60] if run.prompt_text else 'Update'}"])
                        except Exception:
                            pass

                if text_apply_note:
                    result_summary = (result.summary_text + "\n" if result.summary_text else "") + text_apply_note
                else:
                    result_summary = result.summary_text
                safe_summary, _ = redact_secrets(result_summary)
                target_sess_id = run.session_id
                if target_sess_id is None and run.work_item_id is not None:
                    sess_row = self._conn.execute(
                        "SELECT id FROM agent_sessions WHERE project_id = ? AND work_item_id = ? ORDER BY id DESC LIMIT 1",
                        (run.project_id, run.work_item_id),
                    ).fetchone()
                    if sess_row is not None:
                        target_sess_id = int(sess_row["id"])
                    else:
                        new_sess = self._sessions.create(
                            project_id=run.project_id,
                            work_item_id=run.work_item_id,
                            session_kind=(
                                SessionKind.CODING
                                if run.execution_mode == ExecutionMode.WORKSPACE_WRITE
                                else SessionKind.RESEARCH
                            ),
                            adapter_name=run.adapter_name,
                            working_directory=run.working_directory or "",
                        )
                        target_sess_id = new_sess.id
                if target_sess_id is not None:
                    self._append_session_rolling_summary(
                        target_sess_id,
                        f"[Run #{run.id} {run.workflow_type}] {safe_summary[:240]}",
                    )
                completed = self._repo.finalize(
                    run.id,
                    status=final_status,
                    summary_text=safe_summary,
                    model_name=result.model_name or None,
                    prompt_tokens=result.prompt_tokens,
                    completion_tokens=result.completion_tokens,
                    duration_ms=duration_ms,
                    error_message=failure_message,
                )
                assert completed is not None
                GLOBAL_RUN_BROADCASTER.broadcast(
                    run.id,
                    {"type": "status", "run_id": run.id, "status": str(final_status)},
                )
                return completed
        except Exception as exc:
            import traceback
            traceback.print_exc()
            duration_ms = max(0, (time.perf_counter_ns() - start_ns) // 1_000_000)
            err_msg, _ = redact_secrets(str(exc))
            try:
                if isinstance(exc, SecurityViolationError):
                    self.record_trace(
                        run.id,
                        TraceEventType.GUARDRAIL,
                        {"blocked": err_msg},
                    )
                self.record_trace(run.id, TraceEventType.ERROR, {"error": err_msg})
            except Exception:
                pass
            # Reset running task back to OPEN on failure
            resolved_fail_tid = run.task_id
            if resolved_fail_tid is None and run.prompt_text:
                import re
                task_match = re.search(r"Execute Task #(\d+):", run.prompt_text)
                if task_match:
                    resolved_fail_tid = int(task_match.group(1))
            if resolved_fail_tid is not None:
                try:
                    TaskService(self._conn).update_task_status(resolved_fail_tid, TaskStatus.OPEN)
                except Exception:
                    pass
            elif run.work_item_id:
                try:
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

            from app.services.step_chain import CHAIN_MARKER, VERIFY_MARKER, task_id_for_run

            resume_prompt = f"User answer: {safe_answer}"
            if CHAIN_MARKER in (run.prompt_text or ""):
                resume_prompt += f"\n{CHAIN_MARKER}"
            if VERIFY_MARKER in (run.prompt_text or ""):
                resume_prompt += f"\n{VERIFY_MARKER}"
            resumed_run = self._repo.create(
                project_id=run.project_id,
                work_item_id=run.work_item_id,
                task_id=task_id_for_run(run),
                session_id=run.session_id,
                workflow_type=WorkflowType.CONTINUE,
                execution_mode=run.execution_mode,
                adapter_name=run.adapter_name,
                model_name=run.model_name,
                working_directory=run.working_directory,
                prompt_text=resume_prompt,
                status=RunStatus.RUNNING if adapter is not None else RunStatus.QUEUED,
            )
            # The question is answered: close the paused run so it no longer counts as active
            # (it would otherwise block merge/delete and keep the item looking blocked).
            self._repo.finalize(
                run.id,
                status=RunStatus.COMPLETED,
                summary_text=(run.summary_text or "")
                + "\n" + f"[Answered by human; resumed as Run #{resumed_run.id}]",
            )

        if adapter is not None:
            return self.execute_with_adapter(resumed_run.id, adapter)
        return resumed_run

    def close_answered_paused_runs(self) -> list[int]:
        """Repair runs left PAUSED_ON_USER although a later run already resumed the same session.

        Older versions created the resumed run without closing the paused one. Runs are only closed
        when a newer run exists for the same session (or work item and task), so a question that is
        still waiting for an answer is never touched.
        """
        rows = self._conn.execute(
            """
            SELECT p.id, (
                SELECT MIN(r.id) FROM runs r
                WHERE r.id > p.id
                  AND (
                    (p.session_id IS NOT NULL AND r.session_id = p.session_id)
                    OR (p.session_id IS NULL AND p.work_item_id IS NOT NULL
                        AND r.work_item_id = p.work_item_id
                        AND COALESCE(r.task_id, -1) = COALESCE(p.task_id, -1))
                  )
            ) AS next_id
            FROM runs p
            WHERE p.status = 'PAUSED_ON_USER'
            """
        ).fetchall()
        closed: list[int] = []
        for row in rows:
            run_id, next_id = int(row[0]), row[1]
            if next_id is None:
                continue
            with immediate_transaction(self._conn):
                current = self._repo.get_by_id(run_id)
                if current is None or current.status != RunStatus.PAUSED_ON_USER:
                    continue
                self._repo.finalize(
                    run_id,
                    status=RunStatus.COMPLETED,
                    summary_text=(current.summary_text or "")
                    + "\n" + f"[Answered by human; resumed as Run #{int(next_id)}]",
                )
            closed.append(run_id)
        return closed

    def cancel_run(self, run_id: int) -> Run:
        from app.services.process_registry import GLOBAL_PROCESS_REGISTRY

        run = self.get_run(run_id)
        if run.status in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED):
            raise ConflictError(f"Run {run_id} is already in terminal state {run.status}.")
        terminated = GLOBAL_PROCESS_REGISTRY.terminate(run_id)
        try:
            self.record_trace(
                run.id,
                TraceEventType.GUARDRAIL,
                {"event": "user_cancelled", "process_terminated": terminated},
            )
        except Exception:
            pass
        cancelled = self._repo.finalize(run.id, status=RunStatus.CANCELLED)
        assert cancelled is not None
        GLOBAL_RUN_BROADCASTER.broadcast(
            run.id,
            {"type": "status", "run_id": run.id, "status": str(RunStatus.CANCELLED)},
        )
        return cancelled

    def recover_stale_runs(self, *, stale_after_seconds: int = 0) -> list[Run]:
        """Detect stale RUNNING runs from interrupted processes, log guardrail, and mark FAILED."""
        from datetime import datetime, timezone

        recovered: list[Run] = []
        now_dt = datetime.now(timezone.utc)
        with immediate_transaction(self._conn):
            rows = self._conn.execute(
                "SELECT id, heartbeat_at FROM runs WHERE status = 'RUNNING'"
            ).fetchall()
            for r in rows:
                run_id = int(r["id"])
                hb = r["heartbeat_at"]
                if stale_after_seconds > 0 and hb:
                    try:
                        hb_dt = datetime.fromisoformat(str(hb))
                        if (now_dt - hb_dt).total_seconds() < stale_after_seconds:
                            continue
                    except Exception:
                        pass
                msg = "Interrupted by server restart: run marked as FAILED during startup recovery."
                try:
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
                except Exception:
                    pass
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

    def issue_run_token(self, run_id: int) -> str:
        """Generate a per-run capability token and persist its SHA-256 hash on the run row."""
        import hashlib
        import secrets

        self.get_run(run_id)
        raw_token = secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        with immediate_transaction(self._conn):
            self._conn.execute(
                "UPDATE runs SET run_token_hash = ? WHERE id = ?",
                (token_hash, run_id),
            )
        return raw_token

    def _append_session_rolling_summary(self, session_id: int, entry_line: str) -> None:
        """Maintain a bounded rolling compaction summary on agent_sessions."""
        try:
            row = self._conn.execute(
                "SELECT rolling_summary FROM agent_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return
            prev = str(row["rolling_summary"] or "").strip()
            clean_entry = " ".join(entry_line.strip().splitlines())
            combined = f"{prev}\n{clean_entry}".strip() if prev else clean_entry
            from app.services.context_packer import dedupe_summary_lines

            combined = dedupe_summary_lines(combined)
            if len(combined) > 2000:
                lines = combined.splitlines()
                while len("\n".join(lines)) > 2000 and len(lines) > 1:
                    lines.pop(0)
                combined = "\n".join(lines)[-2000:]
            from app.models import utc_now_iso

            self._conn.execute(
                "UPDATE agent_sessions SET rolling_summary = ?, updated_at = ? WHERE id = ?",
                (combined, utc_now_iso(), session_id),
            )
        except Exception:
            pass
