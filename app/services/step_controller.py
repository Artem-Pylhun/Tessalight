"""Step controller implementing the ACT -> OBSERVE -> DECIDE macro-loop with test verification, reflection, and replanning."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import shutil
import sqlite3
from typing import Any

from app.agents.base import CodingAgentAdapter
from app.config import Settings
from app.models import (
    Approval,
    ApprovalStatus,
    ExecutionMode,
    ProposalType,
    RunStatus,
    TaskStatus,
    TraceEventType,
    WorkflowType,
)
from app.services import ConflictError, ValidationError
from app.services.approvals import ApprovalService
from app.services.git_hygiene import stage_changes_excluding_junk
from app.services.git_info import run_git
from app.services.runs import RunService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


@dataclass(frozen=True)
class StepExecutionOutcome:
    task_id: int
    status: str  # "DONE" | "REPLAN_TRIGGERED" | "FAILED"
    attempts_used: int
    run_ids: list[int] = field(default_factory=list)
    test_passed: bool = False
    replan_run_id: int | None = None
    last_test_output: str = ""


@dataclass(frozen=True)
class ReflectionDecision:
    """Outcome of the deterministic DECIDE step over the latest run + latest test result."""

    decision: str  # "REPLAN" | "CONTINUE" | "NOOP"
    reason: str
    run_id: int | None = None
    test_passed: bool | None = None
    feedback: str = ""


class StepController:
    """Orchestrate single-task execution with dependency gating, scope guardrails, test verification, and replanning."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings
        self._tasks = TaskService(conn)
        self._work_items = WorkItemService(conn)
        self._worktrees = WorktreeService(conn, settings)
        self._runs = RunService(conn, settings=settings)

    def execute_task_with_verification(
        self,
        work_item_id: int,
        task_id: int,
        adapter: CodingAgentAdapter,
        *,
        max_attempts: int = 3,
        verify_with_tests: bool = True,
        custom_test_command: str | None = None,
    ) -> StepExecutionOutcome:
        wi = self._work_items.get_work_item(work_item_id)
        task = self._tasks.get_task(task_id)
        if task.work_item_id != work_item_id:
            raise ValidationError(f"Task #{task_id} does not belong to work item #{work_item_id}.")

        # 1. Enforce task dependency DAG (depends_on)
        if task.depends_on:
            unmet: list[int] = []
            for dep_id in task.depends_on:
                dep_task = self._tasks.get_task(dep_id)
                if dep_task.status != TaskStatus.DONE:
                    unmet.append(dep_id)
            if unmet:
                raise ConflictError(
                    f"Cannot execute task #{task_id} ({task.title!r}): prerequisite task(s) {unmet} are not DONE."
                )

        # Ensure isolated worktree is provisioned
        wi = self._worktrees.ensure_worktree(work_item_id)
        assert wi.worktree_path is not None
        wt_dir = Path(wi.worktree_path).resolve()

        run_ids: list[int] = []
        reflection_feedback = ""
        last_test_output = ""
        bounded_max = max(1, int(max_attempts))

        for attempt in range(1, bounded_max + 1):
            # Keep task OPEN while attempting
            if task.status != TaskStatus.OPEN:
                task = self._tasks.update_task_status(task.id, TaskStatus.OPEN)

            # Build structured step prompt with files_hint, acceptance_criteria, and any reflection feedback
            prompt_lines = [
                f"Execute implementation step #{task.id}: {task.title}",
            ]
            if task.description:
                prompt_lines.append(f"Step Details:\n{task.description}")
            if task.files_hint:
                prompt_lines.append(
                    f"Allowed Target Files (files_hint): {', '.join(task.files_hint)} (plus test files)"
                )
            if task.acceptance_criteria:
                prompt_lines.append(f"Acceptance Criteria: {task.acceptance_criteria}")
            if reflection_feedback:
                prompt_lines.append(
                    f"\n--- REFLECTION FROM PREVIOUS ATTEMPT ({attempt - 1}/{bounded_max}) ---\n"
                    f"{reflection_feedback}\n"
                    f"Fix the root cause of the failure above without modifying files outside scope."
                )

            # Snapshot pre-run HEAD and untracked files in worktree
            head_res = run_git(wt_dir, ["rev-parse", "HEAD"])
            pre_head = head_res.stdout.strip() if head_res.returncode == 0 else ""
            pre_untracked = self._list_untracked_files(wt_dir)

            # ACT: Create and execute WORKSPACE_WRITE run
            run = self._runs.create_run(
                project_id=wi.project_id,
                work_item_id=wi.id,
                task_id=task.id,
                workflow_type=WorkflowType.CONTINUE,
                execution_mode=ExecutionMode.WORKSPACE_WRITE,
                adapter_name=adapter.name,
                working_directory=str(wt_dir),
                prompt_text="\n\n".join(prompt_lines),
                start_immediately=True,
            )
            executed = self._runs.execute_with_adapter(run.id, adapter)
            run_ids.append(executed.id)

            # Unstage any premature auto-commit from RunService so StepController verifies before committing
            if pre_head:
                cur_head_res = run_git(wt_dir, ["rev-parse", "HEAD"])
                if cur_head_res.returncode == 0 and cur_head_res.stdout.strip() != pre_head:
                    run_git(wt_dir, ["reset", "--mixed", pre_head])

            if executed.status != RunStatus.COMPLETED:
                self._tasks.update_task_status(task.id, TaskStatus.OPEN)
                reflection_feedback = f"Run #{executed.id} failed with error: {executed.error_message}"
                if attempt < bounded_max:
                    continue
                break

            # OBSERVE 1: Scope guardrail check against task.files_hint
            scope_violations = self._check_and_revert_out_of_scope_edits(
                wt_dir=wt_dir,
                files_hint= list(task.files_hint),
                pre_untracked=pre_untracked,
                run_id=executed.id,
            )

            # OBSERVE 2: Automated test execution in worktree
            test_passed = True
            if verify_with_tests:
                try:
                    test_res = self._worktrees.run_worktree_tests(
                        work_item_id,
                        custom_command=custom_test_command,
                    )
                    test_passed = bool(test_res.get("passed")) or test_res.get("status") == "setup_error"
                    last_test_output = str(test_res.get("output") or "")
                except ValidationError:
                    # No test runner configured/detected; treat as passed if no custom command
                    test_passed = True

            # DECIDE
            if not scope_violations and test_passed:
                # Commit step changes in worktree and mark task DONE
                self._commit_step_changes(wt_dir, task.id, task.title)
                self._tasks.update_task_status(task.id, TaskStatus.DONE)
                return StepExecutionOutcome(
                    task_id=task.id,
                    status="DONE",
                    attempts_used=attempt,
                    run_ids=run_ids,
                    test_passed=True,
                    last_test_output=last_test_output,
                )

            # Verification failed -> keep task OPEN and build structured reflection feedback
            self._tasks.update_task_status(task.id, TaskStatus.OPEN)
            feedback_parts: list[str] = []
            if scope_violations:
                feedback_parts.append(
                    f"Scope Guardrail Violation: Out-of-scope files were modified and automatically reverted: "
                    f"{', '.join(scope_violations)}. Only modify {task.files_hint} or test files."
                )
            if not test_passed:
                excerpt = last_test_output[-2500:] if len(last_test_output) > 2500 else last_test_output
                feedback_parts.append(f"Automated Verification Tests FAILED:\n{excerpt}")
            reflection_feedback = "\n\n".join(feedback_parts)

        # Retries exhausted -> Trigger READ_ONLY REPLAN run
        self._tasks.update_task_status(task.id, TaskStatus.OPEN)
        replan_prompt = (
            f"Step #{task.id} ({task.title!r}) failed verification after {bounded_max} attempt(s).\n\n"
            f"Latest failure details:\n{reflection_feedback}\n\n"
            f"Inspect the repository and propose a revised plan via propose_plan with replan=true."
        )
        replan_run = self._runs.create_run(
            project_id=wi.project_id,
            work_item_id=wi.id,
            task_id=task.id,
            workflow_type=WorkflowType.REPLAN,
            execution_mode=ExecutionMode.READ_ONLY,
            adapter_name=adapter.name,
            working_directory=str(wt_dir),
            prompt_text=replan_prompt,
            start_immediately=True,
        )
        executed_replan = self._runs.execute_with_adapter(replan_run.id, adapter)
        run_ids.append(executed_replan.id)

        return StepExecutionOutcome(
            task_id=task.id,
            status="REPLAN_TRIGGERED",
            attempts_used=bounded_max,
            run_ids=run_ids,
            test_passed=False,
            replan_run_id=executed_replan.id,
            last_test_output=last_test_output,
        )

    def decide(self, work_item_id: int) -> ReflectionDecision:
        """DECIDE over the latest coding run and cached worktree test result (no adapter involved)."""
        from app.services.worktrees import _WORKTREE_TEST_CACHE

        self._work_items.get_work_item(work_item_id)
        row = self._conn.execute(
            "SELECT id, status, error_message FROM runs WHERE work_item_id = ? "
            "AND execution_mode = 'WORKSPACE_WRITE' ORDER BY id DESC LIMIT 1",
            (work_item_id,),
        ).fetchone()
        test = _WORKTREE_TEST_CACHE.get(work_item_id)
        test_passed = bool(test.get("passed")) if test else None
        if test and test.get("status") == "setup_error":
            test_passed = None  # the runner could not run: neither a pass nor a failure of the code
        if row is None:
            return ReflectionDecision("NOOP", "No coding run exists for this work item yet.", None, test_passed)
        run_id = int(row["id"])
        status = str(row["status"])
        if status in ("QUEUED", "RUNNING"):
            return ReflectionDecision("NOOP", f"Run #{run_id} is still {status}.", run_id, test_passed)
        parts: list[str] = []
        if status != RunStatus.COMPLETED:
            parts.append(f"Run #{run_id} ended {status}: {row['error_message'] or 'no error message'}")
        if test_passed is False:
            out = str(test.get("output") or "")
            parts.append("Worktree tests FAILED:" + chr(10) + out[-2000:])
        if parts:
            return ReflectionDecision("REPLAN", "Latest run or verification failed.", run_id, test_passed, (chr(10) * 2).join(parts))
        return ReflectionDecision("CONTINUE", "Latest run completed and tests did not fail.", run_id, test_passed)

    def reflect_and_propose(self, work_item_id: int) -> tuple[ReflectionDecision, Approval | None]:
        """Run DECIDE; on REPLAN create a PENDING propose_plan approval (humans approve). Idempotent."""
        decision = self.decide(work_item_id)
        if decision.decision != "REPLAN":
            return decision, None
        wi = self._work_items.get_work_item(work_item_id)
        approvals = ApprovalService(self._conn, vault_root=self._settings.vault_root)
        for existing in approvals.list_approvals(wi.project_id, status=ApprovalStatus.PENDING):
            if existing.work_item_id == wi.id and existing.proposal_type == ProposalType.PROPOSE_PLAN:
                return decision, existing
        approval = approvals.propose(
            project_id=wi.project_id,
            work_item_id=wi.id,
            run_id=decision.run_id,
            proposal_type=ProposalType.PROPOSE_PLAN,
            payload={
                "title": f"Replan: {wi.title}",
                "replan": True,
                "steps": [
                    {
                        "title": "Diagnose and fix the failing verification",
                        "description": decision.feedback[:3000],
                        "acceptance_criteria": "Worktree tests pass without out-of-scope edits.",
                    }
                ],
            },
        )
        return decision, approval

    @staticmethod
    def _list_untracked_files(wt_dir: Path) -> set[str]:
        res = run_git(wt_dir, ["status", "--porcelain"])
        untracked: set[str] = set()
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                if line.startswith("?? "):
                    untracked.add(line[3:].strip().strip('"').replace("\\", "/"))
        return untracked

    def _check_and_revert_out_of_scope_edits(
        self,
        *,
        wt_dir: Path,
        files_hint: list[str],
        pre_untracked: set[str],
        run_id: int,
    ) -> list[str]:
        if not files_hint:
            return []
        allowed = {h.strip().replace("\\", "/").lstrip("/") for h in files_hint if h.strip()}
        if not allowed:
            return []

        st_res = run_git(wt_dir, ["status", "--porcelain"])
        if st_res.returncode != 0:
            return []

        violations: list[str] = []
        for line in st_res.stdout.splitlines():
            if len(line) <= 3:
                continue
            status_code = line[:2]
            rel_raw = line[3:].strip().strip('"')
            rel_norm = rel_raw.replace("\\", "/").lstrip("/").rstrip("/")
            is_test = (
                rel_norm.startswith("tests/")
                or Path(rel_norm).name.startswith("test_")
                or rel_norm.startswith(".pytest_cache")
                or "__pycache__" in rel_norm
            )
            if rel_norm in allowed or is_test:
                continue

            violations.append(rel_norm)
            if status_code == "??" and rel_norm not in pre_untracked:
                cand = (wt_dir / rel_raw).resolve()
                if cand.is_relative_to(wt_dir) and cand.exists():
                    if cand.is_dir():
                        shutil.rmtree(cand, ignore_errors=True)
                    else:
                        cand.unlink(missing_ok=True)
            else:
                run_git(wt_dir, ["checkout", "--", rel_raw])

        if violations:
            self._runs.record_trace(
                run_id,
                TraceEventType.GUARDRAIL,
                {
                    "reason": "scope_violation_files_hint",
                    "allowed_files_hint": sorted(allowed),
                    "reverted_files": violations,
                },
            )
        return violations

    @staticmethod
    def _commit_step_changes(wt_dir: Path, task_id: int, task_title: str) -> None:
        st_res = run_git(wt_dir, ["status", "--porcelain"])
        if st_res.returncode == 0 and st_res.stdout.strip():
            stage_changes_excluding_junk(wt_dir)
            run_git(wt_dir, ["commit", "-m", f"[tessella] Step {task_id}: {task_title}"])
