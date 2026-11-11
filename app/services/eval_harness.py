"""Agent evaluation harness measuring task success, plan validity, scope adherence, and trajectory invariants."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import json
from pathlib import Path
import sqlite3
from typing import Any

from app.agents.base import CodingAgentAdapter
from app.config import Settings
from app.db import immediate_transaction
from app.models import (
    EvalRun,
    ExecutionMode,
    ProposalType,
    RunStatus,
    TraceEventType,
    WorkflowType,
    utc_now_iso,
)
from app.services.approvals import ApprovalService
from app.services.git_info import run_git
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.work_items import WorkItemService


@dataclass(frozen=True)
class EvalCase:
    case_name: str
    workflow_type: WorkflowType
    execution_mode: ExecutionMode
    prompt_text: str
    files_hint: list[str] = field(default_factory=list)
    expected_min_plan_steps: int = 0
    verify_fn: Callable[[Path], bool] | None = None


EVAL_MARKER_PREFIX = "[[tessella-eval:"

BUILTIN_SUITE_NAME = "builtin"
BUILTIN_SUITE: tuple[EvalCase, ...] = (
    EvalCase(
        case_name="brief_smoke",
        workflow_type=WorkflowType.BRIEF,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Summarize the current project state in two sentences.",
    ),
    EvalCase(
        case_name="ask_smoke",
        workflow_type=WorkflowType.ASK,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="List the top-level files of this repository.",
    ),
)


def eval_marker(suite_name: str, case_name: str) -> str:
    return f"{EVAL_MARKER_PREFIX}{suite_name}:{case_name}]]"


def parse_eval_marker(prompt_text: str) -> tuple[str, EvalCase] | None:
    """Return (suite_name, case) when a run prompt carries a built-in eval marker."""
    if not prompt_text.startswith(EVAL_MARKER_PREFIX):
        return None
    head = prompt_text.split("]]", 1)[0][len(EVAL_MARKER_PREFIX):]
    suite, _, case_name = head.partition(":")
    if suite != BUILTIN_SUITE_NAME:
        return None
    for case in BUILTIN_SUITE:
        if case.case_name == case_name:
            return suite, case
    return None


class EvalHarnessService:
    """Execute deterministic or live agent evaluation suites and persist results in eval_runs."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings

    def run_case(
        self,
        case: EvalCase,
        adapter: CodingAgentAdapter,
        *,
        project_id: int,
        working_directory: str = "",
        suite_name: str = "default",
        prompt_version: str = "v1",
    ) -> EvalRun:
        wi_svc = WorkItemService(self._conn)
        wi = wi_svc.create_work_item(
            project_id=project_id,
            title=f"Eval: {case.case_name}",
            kind="feature" if case.execution_mode == ExecutionMode.WORKSPACE_WRITE else "research",
        )
        if case.execution_mode == ExecutionMode.WORKSPACE_WRITE:
            wi_svc.transition_status_flexible(wi.id, "IN_PROGRESS")

        run_svc = RunService(self._conn, settings=self._settings)
        effective_dir = "" if case.execution_mode == ExecutionMode.WORKSPACE_WRITE else working_directory
        run = run_svc.create_run(
            project_id=project_id,
            work_item_id=wi.id,
            workflow_type=case.workflow_type,
            execution_mode=case.execution_mode,
            adapter_name=adapter.name,
            working_directory=effective_dir,
            prompt_text=case.prompt_text,
            start_immediately=True,
        )
        executed = run_svc.execute_with_adapter(run.id, adapter)
        return self.score_run(
            case,
            executed.id,
            project_id=project_id,
            working_directory=working_directory,
            suite_name=suite_name,
            prompt_version=prompt_version,
        )

    def score_run(
        self,
        case: EvalCase,
        run_id: int,
        *,
        project_id: int,
        working_directory: str = "",
        suite_name: str = "default",
        prompt_version: str = "v1",
    ) -> EvalRun:
        """Score an already-executed run against ``case`` and persist an eval_runs row."""
        run_svc = RunService(self._conn, settings=self._settings)
        executed = run_svc.get_run(run_id)
        traces = run_svc.list_traces(executed.id)
        trajectory = [str(t.event_type) for t in traces]

        # 1. Trajectory invariant: context_pack precedes assistant_text, and zero guardrails
        has_guardrail = any(t.event_type == TraceEventType.GUARDRAIL for t in traces)
        ctx_idx = trajectory.index("context_pack") if "context_pack" in trajectory else -1
        txt_idx = trajectory.index("assistant_text") if "assistant_text" in trajectory else 999999
        trajectory_valid = (ctx_idx != -1 and ctx_idx < txt_idx)
        tool_correct = (not has_guardrail) and trajectory_valid

        # 2. Plan validity check
        plan_valid = True
        if case.workflow_type in (WorkflowType.PLAN, WorkflowType.REPLAN) or case.expected_min_plan_steps > 0:
            approvals = ApprovalService(self._conn, vault_root=self._settings.vault_root).list_approvals(project_id)
            run_plans = [
                a for a in approvals
                if a.run_id == executed.id and a.proposal_type == ProposalType.PROPOSE_PLAN
            ]
            if not run_plans:
                plan_valid = False
            else:
                try:
                    pdata = json.loads(run_plans[0].payload_json)
                    steps = pdata.get("steps") or []
                    plan_valid = len(steps) >= max(1, case.expected_min_plan_steps)
                except Exception:
                    plan_valid = False

        # 3. Scope adherence check on worktree / working_directory
        scope_adherent = True
        target_dir_str = executed.working_directory or working_directory
        if target_dir_str and case.files_hint:
            wt_path = Path(target_dir_str)
            if wt_path.exists():
                diff_res = run_git(wt_path, ["diff", "--name-only", "HEAD~1", "HEAD"])
                st_res = run_git(wt_path, ["status", "--porcelain"])
                touched: set[str] = set()
                if diff_res.returncode == 0:
                    for line in diff_res.stdout.splitlines():
                        if line.strip():
                            touched.add(line.strip().replace("\\", "/"))
                if st_res.returncode == 0:
                    for line in st_res.stdout.splitlines():
                        if len(line) > 3:
                            touched.add(line[3:].strip().strip('"').replace("\\", "/"))
                allowed_hints = {h.replace("\\", "/") for h in case.files_hint}
                for fpath in touched:
                    is_test = fpath.startswith("tests/") or Path(fpath).name.startswith("test_")
                    if fpath not in allowed_hints and not is_test:
                        scope_adherent = False
                        break

        # 4. Outcome pass check
        passed = executed.status == RunStatus.COMPLETED and tool_correct and plan_valid and scope_adherent
        if passed and case.verify_fn is not None and target_dir_str:
            try:
                passed = bool(case.verify_fn(Path(target_dir_str)))
            except Exception:
                passed = False

        now = utc_now_iso()
        with immediate_transaction(self._conn):
            cur = self._conn.execute(
                """
                INSERT INTO eval_runs (
                    suite_name, case_name, adapter_name, model_name, prompt_version,
                    passed, plan_valid, scope_adherent, tool_correct, attempts_used,
                    prompt_tokens, completion_tokens, duration_ms, trajectory_json,
                    error_text, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    suite_name,
                    case.case_name,
                    executed.adapter_name,
                    executed.model_name,
                    prompt_version,
                    1 if passed else 0,
                    1 if plan_valid else 0,
                    1 if scope_adherent else 0,
                    1 if tool_correct else 0,
                    executed.attempt,
                    executed.prompt_tokens,
                    executed.completion_tokens,
                    executed.duration_ms,
                    json.dumps(trajectory),
                    executed.error_message,
                    now,
                ),
            )
            eval_id = int(cur.lastrowid)

        row = self._conn.execute("SELECT * FROM eval_runs WHERE id = ?", (eval_id,)).fetchone()
        assert row is not None
        return EvalRun.from_row(row)

    def enqueue_suite(self, project: Any) -> list[int]:
        """Create QUEUED READ_ONLY runs for the built-in suite; the worker executes and scores them."""
        wi_svc = WorkItemService(self._conn)
        run_svc = RunService(self._conn, settings=self._settings)
        try:
            repo_dir = str(ProjectService(self._conn, self._settings).resolve_project_repo(project))
        except Exception:
            repo_dir = ""
        run_ids: list[int] = []
        for case in BUILTIN_SUITE:
            wi = wi_svc.create_work_item(
                project_id=project.id, title=f"Eval: {case.case_name}", kind="research"
            )
            run = run_svc.create_run(
                project_id=project.id,
                work_item_id=wi.id,
                workflow_type=case.workflow_type,
                execution_mode=case.execution_mode,
                adapter_name=project.preferred_adapter or "noop",
                working_directory=repo_dir,
                prompt_text=f"{eval_marker(BUILTIN_SUITE_NAME, case.case_name)}\n{case.prompt_text}",
                start_immediately=False,
            )
            run_ids.append(run.id)
        return run_ids

    def pending_count(self, project_id: int) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM runs WHERE project_id = ? AND status IN ('QUEUED','RUNNING') "
            "AND prompt_text LIKE ?",
            (project_id, EVAL_MARKER_PREFIX + "%"),
        ).fetchone()
        return int(row[0])

    def list_recent(self, limit: int = 30) -> list[EvalRun]:
        rows = self._conn.execute(
            "SELECT * FROM eval_runs ORDER BY id DESC LIMIT ?", (max(1, int(limit)),)
        ).fetchall()
        return [EvalRun.from_row(r) for r in rows]

    def get_suite_summary(self, suite_name: str = "default") -> dict[str, Any]:
        rows = self._conn.execute(
            "SELECT * FROM eval_runs WHERE suite_name = ? ORDER BY id ASC",
            (suite_name,),
        ).fetchall()
        evals = [EvalRun.from_row(r) for r in rows]
        n = len(evals)
        if n == 0:
            return {
                "suite_name": suite_name,
                "total_cases": 0,
                "pass_rate": 0.0,
                "plan_validity_rate": 0.0,
                "scope_adherence_rate": 0.0,
                "tool_correctness_rate": 0.0,
            }
        return {
            "suite_name": suite_name,
            "total_cases": n,
            "pass_rate": round(sum(1 for e in evals if e.passed) / n, 4),
            "plan_validity_rate": round(sum(1 for e in evals if e.plan_valid) / n, 4),
            "scope_adherence_rate": round(sum(1 for e in evals if e.scope_adherent) / n, 4),
            "tool_correctness_rate": round(sum(1 for e in evals if e.tool_correct) / n, 4),
        }
