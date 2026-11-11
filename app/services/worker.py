"""Internal work-queue orchestrator with bounded concurrency semaphore and cancellation."""

from __future__ import annotations

from collections.abc import Callable
import logging
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from app.agents.antigravity import AntigravityAgentAdapter
from app.agents.base import CodingAgentAdapter
from app.agents.hermes import HermesAgentAdapter
from app.agents.noop import NoopAgentAdapter
from app.config import Settings, normalize_working_directory
from app.db import connect_db
from app.models import ExecutionMode, Run, RunStatus
from app.services.runs import RunService

logger = logging.getLogger(__name__)


class RunWorker:
    """Internal work-queue worker that dequeues runs respecting bounded concurrency."""

    def __init__(
        self,
        settings: Settings,
        *,
        adapter_factory: Callable[[str, int], CodingAgentAdapter] | None = None,
    ) -> None:
        self._settings = settings
        self._semaphore = threading.Semaphore(settings.max_concurrent_runs)
        self._running = False
        self._thread: threading.Thread | None = None
        self._wakeup_event = threading.Event()
        self._adapter_factory = adapter_factory
        self._active_runs: set[int] = set()
        self._lock = threading.Lock()

    def default_adapter_factory(self, adapter_name: str, run_id: int) -> CodingAgentAdapter:
        from app.agents.factory import build_adapter

        return build_adapter(adapter_name, self._settings, run_id)

    def get_adapter(self, adapter_name: str, run_id: int) -> CodingAgentAdapter:
        if self._adapter_factory is not None:
            return self._adapter_factory(adapter_name, run_id)
        return self.default_adapter_factory(adapter_name, run_id)

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            # Perform startup recovery for any stale RUNNING runs
            conn = connect_db(self._settings.db_path)
            try:
                recovered = RunService(conn, settings=self._settings).recover_stale_runs()
                if recovered:
                    logger.info("Recovered %d stale runs on worker startup.", len(recovered))
            finally:
                conn.close()

            self._thread = threading.Thread(
                target=self._worker_loop, daemon=True, name="tessella-run-worker"
            )
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        with self._lock:
            if not self._running:
                return
            self._running = False
            self._wakeup_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def notify(self) -> None:
        """Wake up worker immediately when a new run is enqueued."""
        self._wakeup_event.set()

    def cancel_run(self, run_id: int) -> Run:
        conn = connect_db(self._settings.db_path)
        try:
            return RunService(conn, settings=self._settings).cancel_run(run_id)
        finally:
            conn.close()

    def _worker_loop(self) -> None:
        while self._running:
            self._wakeup_event.clear()
            processed_any = self._drain_eligible_runs()
            if not processed_any:
                self._wakeup_event.wait(timeout=0.2)

    def _drain_eligible_runs(self) -> bool:
        """Attempt to acquire semaphore and execute next eligible QUEUED run."""
        if not self._semaphore.acquire(blocking=False):
            return False

        run_info = self._claim_next_eligible_run()
        if run_info is None:
            self._semaphore.release()
            return False

        run_id, adapter_name = run_info
        worker_task = threading.Thread(
            target=self._execute_run_task,
            args=(run_id, adapter_name),
            daemon=True,
            name=f"run-{run_id}-task",
        )
        worker_task.start()
        return True

    def _claim_next_eligible_run(self) -> tuple[int, str] | None:
        conn = connect_db(self._settings.db_path)
        try:
            # Query queued runs in FIFO order
            cur = conn.execute(
                """
                SELECT id, workflow_type, execution_mode, work_item_id, working_directory, adapter_name
                FROM runs
                WHERE status = 'QUEUED'
                ORDER BY id ASC
                """
            )
            candidates = cur.fetchall()
            for cand in candidates:
                run_id = int(cand["id"])
                with self._lock:
                    if run_id in self._active_runs:
                        continue

                mode = ExecutionMode(str(cand["execution_mode"]))
                work_item_id = int(cand["work_item_id"]) if cand["work_item_id"] is not None else None
                raw_dir = str(cand["working_directory"] or "")
                clean_dir = normalize_working_directory(raw_dir)
                adapter_name = str(cand["adapter_name"] or "noop")

                if mode == ExecutionMode.WORKSPACE_WRITE:
                    conflict = False
                    if work_item_id is not None:
                        row = conn.execute(
                            """
                            SELECT id FROM runs
                            WHERE execution_mode = 'WORKSPACE_WRITE'
                              AND status = 'RUNNING'
                              AND work_item_id = ?
                            LIMIT 1
                            """,
                            (work_item_id,),
                        ).fetchone()
                        if row is not None:
                            conflict = True

                    if not conflict and clean_dir:
                        row = conn.execute(
                            """
                            SELECT id FROM runs
                            WHERE execution_mode = 'WORKSPACE_WRITE'
                              AND status = 'RUNNING'
                              AND working_directory = ?
                            LIMIT 1
                            """,
                            (clean_dir,),
                        ).fetchone()
                        if row is not None:
                            conflict = True

                    if conflict:
                        continue  # Skip this write run candidate until conflicting run finishes

                # Eligible candidate found!
                with self._lock:
                    self._active_runs.add(run_id)
                return run_id, adapter_name

            return None
        finally:
            conn.close()

    def _maybe_score_eval(self, conn: sqlite3.Connection, run: Run) -> None:
        from app.services.eval_harness import EvalHarnessService, parse_eval_marker

        parsed = parse_eval_marker(run.prompt_text or "")
        if parsed is None:
            return
        suite, case = parsed
        try:
            EvalHarnessService(conn, self._settings).score_run(
                case,
                run.id,
                project_id=run.project_id,
                working_directory=run.working_directory or "",
                suite_name=suite,
            )
        except Exception:
            logger.exception("Eval scoring failed for run %d", run.id)

    def _maybe_finalize_agent_review(self, conn: sqlite3.Connection, run: Run) -> None:
        """Turn a finished human-triggered agent-review run into PR line comments (never direct writes)."""
        from app.services.router import AGENT_REVIEW_MARKER, RoleRouter

        if AGENT_REVIEW_MARKER not in (run.prompt_text or ""):
            return
        try:
            RoleRouter(conn, self._settings).finalize_review_run(run.id)
        except Exception:
            logger.exception("Agent review finalization failed for run %d", run.id)

    def _execute_run_task(self, run_id: int, adapter_name: str) -> None:
        conn = connect_db(self._settings.db_path)
        try:
            svc = RunService(conn, settings=self._settings)
            run = svc.get_run(run_id)
            if run.status != RunStatus.QUEUED:
                return

            adapter = self.get_adapter(adapter_name, run_id)
            executed = svc.execute_with_adapter(run_id, adapter)
            self._maybe_score_eval(conn, executed)
            self._maybe_finalize_agent_review(conn, executed)
        except Exception:
            logger.exception("Error executing run %d in worker task", run_id)
        finally:
            from app.services.telemetry import push_run_trace_async

            push_run_trace_async(conn, run_id)
            with self._lock:
                self._active_runs.discard(run_id)
            self._semaphore.release()
            conn.close()
            # Notify worker to pick up next queued run immediately
            self.notify()
