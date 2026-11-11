"""Routes wiring router.py / step_controller.py / workflow_graph.py to the app (enqueue-only, human-gated)."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient
import pytest

from app.agents.base import AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.config import Settings
from app.models import ApprovalStatus, ExecutionMode, ProposalType, RunStatus, WorkItemKind
from app.services.approvals import ApprovalService
from app.services.pr_comments import PRCommentService
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.work_items import WorkItemService
from app.services.worker import RunWorker
from app.services.worktrees import WorktreeService, _WORKTREE_TEST_CACHE


class _ExplodingAdapter(CodingAgentAdapter):
    """Fails the test if any route executes an adapter in the request thread."""

    @property
    def name(self) -> str:
        return "noop"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:  # pragma: no cover
        raise AssertionError("adapter must not run in the request thread")


class _ReviewerAdapter(CodingAgentAdapter):
    @property
    def name(self) -> str:
        return "noop"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        assert request.execution_mode == ExecutionMode.READ_ONLY
        findings = [
            {"file_path": "src.py", "line_number": 2, "comment_text": "Add type hints"},
            {"file_path": "../../etc/passwd", "line_number": 1, "comment_text": "escape attempt"},
        ]
        return AgentRunResult(summary_text=json.dumps(findings), assistant_messages=[])


@pytest.fixture
def ctx(settings: Settings, db_conn, temp_git_repo):
    from app.main import create_app

    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", preferred_adapter="noop", focus=True
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="Feat", description="d", kind=WorkItemKind.FEATURE
    )
    client = TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")
    client.get("/")
    headers = {"Origin": f"http://127.0.0.1:{settings.port}", "Accept": "application/json"}
    return proj, wi, client, headers


def _with_worktree(settings, db_conn, wi):
    wi = WorktreeService(db_conn, settings).ensure_worktree(wi.id)
    (__import__("pathlib").Path(wi.worktree_path) / "src.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    return wi


def test_agent_review_enqueues_then_worker_stores_comments_only(settings, db_conn, ctx) -> None:
    proj, wi, client, headers = ctx
    wi = _with_worktree(settings, db_conn, wi)

    r = client.post(f"/work-items/{wi.id}/agent-review", headers=headers)
    assert r.status_code == 202
    run_id = r.json()["run_id"]
    run = RunService(db_conn, settings=settings).get_run(run_id)
    assert run.status == RunStatus.QUEUED and run.execution_mode == ExecutionMode.READ_ONLY
    assert PRCommentService(db_conn).list_comments(wi.id) == []  # nothing happened in-request

    RunWorker(settings, adapter_factory=lambda name, rid: _ReviewerAdapter())._execute_run_task(run_id, "noop")
    comments = PRCommentService(db_conn).list_comments(wi.id)
    assert [(c.file_path, c.line_number) for c in comments] == [("src.py", 2)]
    assert comments[0].comment_text.startswith("[Agent Reviewer]")

    # finalize is idempotent
    from app.services.router import RoleRouter

    assert RoleRouter(db_conn, settings).finalize_review_run(run_id) == []
    assert len(PRCommentService(db_conn).list_comments(wi.id)) == 1


def test_agent_review_form_redirects_with_safe_return_to(settings, db_conn, ctx) -> None:
    _, wi, client, headers = ctx
    wi = _with_worktree(settings, db_conn, wi)
    h = {"Origin": headers["Origin"]}
    ok = client.post(
        f"/work-items/{wi.id}/agent-review",
        data={"return_to": f"/?view=workstation&wi={wi.id}"},
        headers=h,
        follow_redirects=False,
    )
    assert ok.status_code == 303 and ok.headers["location"].startswith("/?view=workstation")
    for bad in ("//evil.example/x", "https://evil.example", "javascript:alert(1)"):
        r = client.post(
            f"/work-items/{wi.id}/agent-review", data={"return_to": bad}, headers=h, follow_redirects=False
        )
        assert r.headers["location"] == "/"


def test_agent_review_requires_worktree_and_known_id(ctx) -> None:
    _, wi, client, headers = ctx
    assert client.post(f"/work-items/{wi.id}/agent-review", headers=headers).status_code == 400
    assert client.post("/work-items/99999/agent-review", headers=headers).status_code == 404


def test_reflect_creates_pending_plan_proposal_only(settings, db_conn, ctx) -> None:
    proj, wi, client, headers = ctx
    assert client.post("/work-items/99999/reflect", headers=headers).status_code == 404

    # no coding run -> NOOP
    r = client.post(f"/work-items/{wi.id}/reflect", headers=headers)
    assert r.status_code == 200 and r.json()["decision"]["decision"] == "NOOP"

    run = RunService(db_conn, settings=settings).create_run(
        project_id=proj.id,
        work_item_id=wi.id,
        workflow_type="continue",
        execution_mode=ExecutionMode.WORKSPACE_WRITE,
        working_directory=str(settings.worktrees_dir / "wt"),
        prompt_text="x",
    )
    db_conn.execute("UPDATE runs SET status = 'FAILED', error_message = 'boom' WHERE id = ?", (run.id,))
    db_conn.commit()

    r = client.post(f"/work-items/{wi.id}/reflect", headers=headers)
    assert r.status_code == 201 and r.json()["decision"]["decision"] == "REPLAN"
    again = client.post(f"/work-items/{wi.id}/reflect", headers=headers)
    assert again.json()["approval_id"] == r.json()["approval_id"]  # duplicate submission reuses

    approvals = ApprovalService(db_conn, vault_root=settings.vault_root).list_approvals(proj.id)
    assert len(approvals) == 1
    assert approvals[0].status == ApprovalStatus.PENDING
    assert approvals[0].proposal_type == ProposalType.PROPOSE_PLAN
    assert json.loads(approvals[0].payload_json)["replan"] is True
    # no tasks were created: only an approval executes a plan
    assert db_conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_reflect_continue_when_run_ok_and_tests_pass(settings, db_conn, ctx) -> None:
    proj, wi, client, headers = ctx
    run = RunService(db_conn, settings=settings).create_run(
        project_id=proj.id, work_item_id=wi.id, workflow_type="continue",
        execution_mode=ExecutionMode.WORKSPACE_WRITE, working_directory=str(settings.worktrees_dir / "wt"),
        prompt_text="x",
    )
    db_conn.execute("UPDATE runs SET status = 'COMPLETED' WHERE id = ?", (run.id,))
    db_conn.commit()
    _WORKTREE_TEST_CACHE[wi.id] = {"passed": True, "output": "ok"}
    try:
        r = client.post(f"/work-items/{wi.id}/reflect", headers=headers)
    finally:
        _WORKTREE_TEST_CACHE.pop(wi.id, None)
    assert r.json()["decision"]["decision"] == "CONTINUE" and r.json()["approval_id"] is None


def test_research_fanout_caps_at_three_and_enqueues(settings, db_conn, ctx) -> None:
    proj, _, client, headers = ctx
    r = client.post(f"/projects/{proj.id}/research-fanout", json={"question": "How is auth done?", "n": 9}, headers=headers)
    assert r.status_code == 202 and len(r.json()["run_ids"]) == 3
    svc = RunService(db_conn, settings=settings)
    for rid in r.json()["run_ids"]:
        run = svc.get_run(rid)
        assert run.status == RunStatus.QUEUED
        assert run.execution_mode == ExecutionMode.READ_ONLY and str(run.workflow_type) == "research"
        assert "How is auth done?" in run.prompt_text
    assert client.post(f"/projects/{proj.id}/research-fanout", json={"question": "  "}, headers=headers).status_code == 400
    assert client.post("/projects/99999/research-fanout", json={"question": "q"}, headers=headers).status_code == 404


def test_post_routes_reject_bad_origin(ctx) -> None:
    proj, wi, client, headers = ctx
    evil = {**headers, "Origin": "http://evil.example"}
    for url, body in (
        (f"/work-items/{wi.id}/agent-review", {}),
        (f"/work-items/{wi.id}/reflect", {}),
        (f"/projects/{proj.id}/research-fanout", {"question": "q"}),
    ):
        assert client.post(url, json=body, headers=evil).status_code in (400, 403)


def test_workflow_graph_partial_and_json(ctx) -> None:
    _, wi, client, _ = ctx
    html = client.get(f"/workflows/graph/{wi.id}")
    assert html.status_code == 200 and "workflow-graph" in html.text and "Human Plan Approval Gate" in html.text
    js = client.get(f"/workflows/graph/{wi.id}", headers={"Accept": "application/json"}).json()
    assert js["current_node"] and any(n["active"] for n in js["nodes"])
    assert {n["gate_status"] for n in js["nodes"] if n["is_human_gate"]} <= {"waiting for human", "passed", "closed"}
    assert client.get("/workflows/graph/99999").status_code == 404


def test_agent_actions_partial_renders(settings, ctx) -> None:
    from app.api.deps import templates

    _, wi, _, _ = ctx
    tpl = templates.env.get_template("partials/work_item_agent_actions.html")
    no_wt = tpl.render(wi=wi)
    assert "Reflect &amp; replan" in no_wt and "Review diff with agent" not in no_wt
    assert 'name="return_to" value="/?view=workstation&amp;wi=%d"' % wi.id in no_wt
    import dataclasses

    with_wt = tpl.render(wi=dataclasses.replace(wi, worktree_path="/x"))
    assert "Review diff with agent" in with_wt and "Research fan-out" in with_wt
