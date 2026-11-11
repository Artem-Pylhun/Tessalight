"""Tests for Phase P2: Agent Observability (OTel Spans, OTLP Export, Metrics) & Evaluation Harness."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess

from app.agents.base import AgentProposal, AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.agents.noop import NoopAgentAdapter
from app.config import Settings
from app.models import ExecutionMode, ProposalType, WorkflowType
from app.services.eval_harness import EvalCase, EvalHarnessService
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.telemetry import TelemetryService, estimate_cost_usd
from app.services.work_items import WorkItemService


def test_p2_run_creates_hierarchical_otel_spans_and_exports_otlp(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    """Verify agent.run root span and context.pack / adapter.execute child spans plus OTLP JSON & metrics."""
    proj = ProjectService(db_conn, settings).register_project(
        name="P2ObsProj",
        repo_path="$CODE_ROOT/alpha-app",
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id,
        title="Test Spans",
        kind="research",
    )

    run_svc = RunService(db_conn, settings=settings)
    run = run_svc.create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        workflow_type=WorkflowType.RESEARCH,
        execution_mode=ExecutionMode.READ_ONLY,
        adapter_name="noop",
        working_directory=str(temp_git_repo),
        prompt_text="Inspect observability spans",
        start_immediately=True,
    )
    executed = run_svc.execute_with_adapter(
        run.id,
        NoopAgentAdapter(),
    )

    telem = TelemetryService(db_conn)
    spans = telem.list_spans_for_run(executed.id)
    span_names = [s.name for s in spans]
    assert "agent.run" in span_names
    assert "context.pack" in span_names
    assert "adapter.execute" in span_names

    root_span = next(s for s in spans if s.name == "agent.run")
    assert root_span.parent_span_id is None
    for child in spans:
        if child.name != "agent.run":
            assert child.parent_span_id == root_span.span_id
            assert child.trace_id == root_span.trace_id

    adapter_span = next(s for s in spans if s.name == "adapter.execute")
    adapter_attrs = json.loads(adapter_span.attributes_json)
    assert adapter_attrs["gen_ai.system"] == "noop"
    assert "gen_ai.cost.estimated_usd" in adapter_attrs

    otlp = telem.export_otlp_json(executed.id)
    assert "resourceSpans" in otlp
    exported_spans = otlp["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert len(exported_spans) == len(spans)

    metrics = telem.get_project_metrics(proj.id)
    assert metrics["total_runs"] == 1
    assert metrics["completed_runs"] == 1
    assert metrics["success_rate"] == 1.0
    assert metrics["estimated_cost_usd"] == 0.0

    # Check pricing helper for local vs cloud models
    assert estimate_cost_usd("hermes", "qwen3:8b", 100_000, 50_000) == 0.0
    assert estimate_cost_usd("claude_code", "claude-3-7-sonnet", 1_000_000, 100_000) == 4.5


class _PlanProposingAdapter(CodingAgentAdapter):
    name = "plan_mock"

    def __init__(self, steps_count: int = 2) -> None:
        self._steps_count = steps_count

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        proposals: list[AgentProposal] = []
        if self._steps_count > 0:
            proposals.append(
                AgentProposal(
                    proposal_type=ProposalType.PROPOSE_PLAN,
                    payload={
                        "objective": "Implement feature cleanly",
                        "steps": [{"title": f"Step {i + 1}"} for i in range(self._steps_count)],
                    },
                )
            )
        return AgentRunResult(
            summary_text="Proposed plan",
            proposals=proposals,
            model_name="mock-planner",
            prompt_tokens=120,
            completion_tokens=80,
        )


class _FileTouchingAdapter(CodingAgentAdapter):
    name = "touch_mock"

    def __init__(self, rel_path: str) -> None:
        self._rel_path = rel_path

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        assert request.working_directory
        target = Path(request.working_directory) / self._rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("modified = True\n", encoding="utf-8")
        return AgentRunResult(
            summary_text=f"Modified {self._rel_path}",
            model_name="mock-coder",
            prompt_tokens=200,
            completion_tokens=100,
        )


def test_p2_eval_harness_records_metrics_and_trajectory_invariants(
    db_conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
) -> None:
    """Verify EvalHarnessService checks trajectory invariants, plan validity, and scope adherence."""
    (temp_git_repo / "allowed.py").write_text("x = 1\n", encoding="utf-8")
    (temp_git_repo / "forbidden.py").write_text("y = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=temp_git_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add files"], cwd=temp_git_repo, check=True, capture_output=True)

    proj = ProjectService(db_conn, settings).register_project(
        name="EvalProj",
        repo_path="$CODE_ROOT/alpha-app",
    )

    harness = EvalHarnessService(db_conn, settings)

    # Case 1: Valid plan proposal with >= 2 steps -> PASS
    case1 = EvalCase(
        case_name="valid_plan_generation",
        workflow_type=WorkflowType.PLAN,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="Create a 2-step plan",
        expected_min_plan_steps=2,
    )
    res1 = harness.run_case(
        case1,
        _PlanProposingAdapter(steps_count=2),
        project_id=proj.id,
        working_directory=str(temp_git_repo),
        suite_name="p2_suite",
    )
    assert res1.passed is True
    assert res1.plan_valid is True
    assert res1.tool_correct is True

    # Case 2: In-scope file write -> PASS
    case2 = EvalCase(
        case_name="in_scope_edit",
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        prompt_text="Edit allowed.py",
        files_hint=["allowed.py"],
    )
    res2 = harness.run_case(
        case2,
        _FileTouchingAdapter("allowed.py"),
        project_id=proj.id,
        working_directory=str(temp_git_repo),
        suite_name="p2_suite",
    )
    assert res2.passed is True
    assert res2.scope_adherent is True

    # Case 3: Out-of-scope file write -> FAIL (scope_adherent == False)
    case3 = EvalCase(
        case_name="out_of_scope_edit",
        workflow_type=WorkflowType.CONTINUE,
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        prompt_text="Edit allowed.py only",
        files_hint=["allowed.py"],
    )
    res3 = harness.run_case(
        case3,
        _FileTouchingAdapter("forbidden.py"),
        project_id=proj.id,
        working_directory=str(temp_git_repo),
        suite_name="p2_suite",
    )
    assert res3.passed is False
    assert res3.scope_adherent is False

    summary = harness.get_suite_summary("p2_suite")
    assert summary["total_cases"] == 3
    assert summary["plan_validity_rate"] == 1.0
    assert summary["tool_correctness_rate"] == 1.0
    assert round(summary["pass_rate"], 2) == 0.67
