"""Step-by-step Implement chain, no-change failure rule, step checklist UI, and the review guard."""

from __future__ import annotations

from pathlib import Path
import re
import sqlite3
import subprocess

from fastapi.testclient import TestClient
import pytest

from app.agents.base import AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.config import Settings
from app.main import create_app
from app.models import RunStatus, TaskStatus, WorkItemStatus
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.step_chain import CHAIN_MARKER, detect_text_tool_calls
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService

TOOL_TEXT = (
    'I will create the file:\n```json\n{"name": "write_file", "arguments": '
    '{"path": "a.txt", "content": "x"}}\n```'
)
PASS_CMD = 'python -c "import sys; sys.exit(0)"'
FAIL_CMD = 'python -c "import sys; sys.exit(1)"'


class ScriptedAdapter(CodingAgentAdapter):
    """Writes a file for steps whose title is not in `idle`/`toolcall`; otherwise changes nothing."""

    def __init__(self, idle: set[str] = frozenset(), toolcall: set[str] = frozenset()) -> None:
        self.idle = set(idle)
        self.toolcall = set(toolcall)
        self.seen: list[str] = []

    @property
    def name(self) -> str:
        return "noop"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        prompt = request.prompt_text or ""
        m = re.search(r"Execute Task #(\d+): ([^\n]*)", prompt)
        title = m.group(2).strip() if m else "fallback"
        self.seen.append(title)
        if title in self.toolcall:
            return AgentRunResult(summary_text=TOOL_TEXT, assistant_messages=[TOOL_TEXT], model_name="fake")
        if title not in self.idle:
            safe = re.sub(r"\W+", "_", title)
            (Path(request.working_directory) / f"{safe}.txt").write_text(f"{title}\n", encoding="utf-8")
        return AgentRunResult(summary_text=f"did {title}", assistant_messages=[f"did {title}"], model_name="fake")


class FakeWorker:
    """Pretends a background worker exists so routes only enqueue (QUEUED) instead of running inline."""

    _running = True

    def notify(self) -> None:
        pass


def _client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")


def _post(client: TestClient, url: str, data: dict[str, str] | None = None, *, json: bool = False):
    headers = {"Origin": f"http://127.0.0.1:{client.base_url.port}"}
    if json:
        headers["Accept"] = "application/json"
    return client.post(url, data=data or {}, headers=headers, follow_redirects=False)


def _setup(
    conn: sqlite3.Connection,
    settings: Settings,
    temp_git_repo: Path,
    titles: list[str],
    *,
    status: str = "READY",
    test_command: str = "",
):
    proj = ProjectService(conn, settings).register_project(
        name="Chain",
        repo_path="$CODE_ROOT/alpha-app",
        preferred_adapter="noop",
        test_command=test_command,
    )
    wi_svc = WorkItemService(conn)
    wi = wi_svc.create_work_item(project_id=proj.id, title="Chain feature", kind="feature")
    wi_svc.transition_status_flexible(wi.id, status)
    tsvc = TaskService(conn)
    tasks = [tsvc.create_task(project_id=proj.id, work_item_id=wi.id, title=t) for t in titles]
    return proj, wi, tasks


def _use_adapter(monkeypatch: pytest.MonkeyPatch, adapter: CodingAgentAdapter) -> None:
    monkeypatch.setattr("app.api.routes_runs.build_adapter_for_run", lambda name, settings, run_id: adapter)


def _runs(conn: sqlite3.Connection, wi_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM runs WHERE work_item_id = ? ORDER BY id", (wi_id,)).fetchall()


def _drain_worker(
    conn: sqlite3.Connection, settings: Settings, adapter: CodingAgentAdapter, limit: int = 99
) -> int:
    """Run QUEUED runs one by one like the background worker does (no chain factory)."""
    svc = RunService(conn, settings=settings)
    n = 0
    while n < limit:
        row = conn.execute("SELECT id FROM runs WHERE status = 'QUEUED' ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return n
        svc.execute_with_adapter(int(row["id"]), adapter)
        n += 1
    return n


def _git_log(wt: str) -> str:
    return subprocess.run(
        ["git", "log", "--format=%s"], cwd=wt, capture_output=True, text=True, shell=False, check=True
    ).stdout


def test_detect_text_tool_calls() -> None:
    assert detect_text_tool_calls(TOOL_TEXT)
    assert detect_text_tool_calls('{"name": "run_command", "arguments": {"cmd": "ls"}}')
    assert not detect_text_tool_calls("I edited the file and everything works.")
    assert not detect_text_tool_calls('{"name": "write_file"}')  # no arguments object


def test_implement_enqueues_only_first_task_then_hook_enqueues_next(
    db_conn, settings, temp_git_repo, monkeypatch
) -> None:
    proj, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta", "Gamma"])
    adapter = ScriptedAdapter()
    _use_adapter(monkeypatch, adapter)
    client = _client(settings)
    client.get("/")
    client.app.state.worker = FakeWorker()

    resp = _post(client, f"/work-items/{wi.id}/implement-plan", json=True)
    assert resp.status_code == 201
    runs = _runs(db_conn, wi.id)
    assert len(runs) == 1
    assert runs[0]["task_id"] == tasks[0].id
    assert runs[0]["status"] == "QUEUED"
    assert runs[0]["execution_mode"] == "WORKSPACE_WRITE"
    assert f"Execute Task #{tasks[0].id}: Alpha" in runs[0]["prompt_text"]
    assert CHAIN_MARKER in runs[0]["prompt_text"]
    tsvc = TaskService(db_conn)
    assert tsvc.get_task(tasks[1].id).status == TaskStatus.OPEN

    # A second Implement while the first run is queued must not create another run.
    again = _post(client, f"/work-items/{wi.id}/implement-plan", json=True)
    assert again.status_code == 409
    assert len(_runs(db_conn, wi.id)) == 1

    # Worker executes run 1 -> task DONE, committed, next run enqueued (not executed inline).
    svc = RunService(db_conn, settings=settings)
    done = svc.execute_with_adapter(runs[0]["id"], adapter)
    assert done.status == RunStatus.COMPLETED
    assert tsvc.get_task(tasks[0].id).status == TaskStatus.DONE
    wt = WorkItemService(db_conn).get_work_item(wi.id).worktree_path
    assert f"Task #{tasks[0].id}: Alpha" in _git_log(wt)
    runs = _runs(db_conn, wi.id)
    assert [r["task_id"] for r in runs] == [tasks[0].id, tasks[1].id]
    assert runs[1]["status"] == "QUEUED" and CHAIN_MARKER in runs[1]["prompt_text"]
    assert adapter.seen == ["Alpha"]


def test_no_change_run_fails_and_stops_chain(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta"])
    adapter = ScriptedAdapter(idle={"Alpha"})
    _use_adapter(monkeypatch, adapter)
    client = _client(settings)  # no worker: synchronous chain
    client.get("/")

    resp = _post(client, f"/work-items/{wi.id}/implement-plan", json=True)
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "FAILED"
    assert body["error_message"] == "Agent made no changes for step 1."
    runs = _runs(db_conn, wi.id)
    assert len(runs) == 1  # chain stopped
    tsvc = TaskService(db_conn)
    assert tsvc.get_task(tasks[0].id).status == TaskStatus.OPEN
    assert tsvc.get_task(tasks[1].id).status == TaskStatus.OPEN
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.IN_PROGRESS


def test_text_tool_calls_are_called_out(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha"])
    _use_adapter(monkeypatch, ScriptedAdapter(toolcall={"Alpha"}))
    c = _client(settings)
    c.get("/")
    resp = _post(c, f"/work-items/{wi.id}/implement-plan", json=True)
    msg = resp.json()["error_message"]
    assert resp.json()["status"] == "FAILED"
    assert msg.startswith("Agent made no changes for step 1.")
    assert "printed tool calls as text" in msg and "tool-capable model or Claude Code" in msg
    assert TaskService(db_conn).get_task(tasks[0].id).status == TaskStatus.OPEN


def test_fallback_without_tasks_fails_when_nothing_changes(
    db_conn, settings, temp_git_repo, monkeypatch
) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="NoTasks", repo_path="$CODE_ROOT/alpha-app", preferred_adapter="noop"
    )
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(project_id=proj.id, title="Bare", kind="feature", description="do it")
    wi_svc.transition_status_flexible(wi.id, "READY")
    _use_adapter(monkeypatch, ScriptedAdapter(idle={"fallback"}))
    c = _client(settings)
    c.get("/")
    resp = _post(c, f"/work-items/{wi.id}/implement-plan", json=True)
    assert resp.status_code == 201
    assert resp.json()["status"] == "FAILED"
    assert resp.json()["error_message"] == "Agent made no changes."


def test_single_run_step_does_not_chain(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta"], status="IN_PROGRESS")
    adapter = ScriptedAdapter()
    _use_adapter(monkeypatch, adapter)
    c = _client(settings)
    c.get("/")
    resp = _post(c, f"/work-items/{wi.id}/tasks/{tasks[0].id}/run", json=True)
    assert resp.status_code == 201
    tsvc = TaskService(db_conn)
    assert tsvc.get_task(tasks[0].id).status == TaskStatus.DONE
    assert tsvc.get_task(tasks[1].id).status == TaskStatus.OPEN
    assert len(_runs(db_conn, wi.id)) == 1
    assert CHAIN_MARKER not in _runs(db_conn, wi.id)[0]["prompt_text"]
    assert adapter.seen == ["Alpha"]


def test_full_chain_moves_to_review_when_tests_pass_never_done(
    db_conn, settings, temp_git_repo, monkeypatch
) -> None:
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta", "Gamma"], test_command=PASS_CMD)
    adapter = ScriptedAdapter()
    _use_adapter(monkeypatch, adapter)
    c = _client(settings)
    c.get("/")
    resp = _post(c, f"/work-items/{wi.id}/implement-plan", json=True)
    assert resp.status_code == 201
    assert adapter.seen == ["Alpha", "Beta", "Gamma"]
    tsvc = TaskService(db_conn)
    assert all(tsvc.get_task(t.id).status == TaskStatus.DONE for t in tasks)
    final = WorkItemService(db_conn).get_work_item(wi.id)
    assert final.status == WorkItemStatus.READY_FOR_REVIEW
    assert final.status != WorkItemStatus.DONE
    events = WorkItemService(db_conn).list_events(wi.id)
    assert any("All 3 steps done; tests passed" in (e.detail_json or "") for e in events)


def test_full_chain_without_test_runner_moves_to_review(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    from app.services import ValidationError

    def _no_runner(self, work_item_id, **kw):
        raise ValidationError("No test command configured or detected.")

    monkeypatch.setattr(WorktreeService, "run_worktree_tests", _no_runner)
    _, wi, _ = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta"])
    _use_adapter(monkeypatch, ScriptedAdapter())
    c = _client(settings)
    c.get("/")
    _post(c, f"/work-items/{wi.id}/implement-plan", json=True)
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW


def test_failing_tests_stop_chain_after_the_step_but_keep_its_commit(
    db_conn, settings, temp_git_repo, monkeypatch
) -> None:
    """Tests now run after EVERY changed step: failure keeps the commit, reopens the task, stops the chain."""
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta"], test_command=FAIL_CMD)
    adapter = ScriptedAdapter()
    _use_adapter(monkeypatch, adapter)
    client = _client(settings)
    client.get("/")
    _post(client, f"/work-items/{wi.id}/implement-plan", json=True)
    assert adapter.seen == ["Alpha"]  # chain stopped before step 2
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.IN_PROGRESS
    tsvc = TaskService(db_conn)
    assert tsvc.get_task(tasks[0].id).status == TaskStatus.OPEN
    assert tsvc.get_task(tasks[1].id).status == TaskStatus.OPEN
    wt = WorkItemService(db_conn).get_work_item(wi.id).worktree_path
    assert "Task #1: Alpha" in _git_log(wt)  # committed so it can be inspected / reverted
    run = _runs(db_conn, wi.id)[0]
    assert run["status"] == "FAILED"
    assert "Tests failed after step 1" in run["error_message"]
    card = _card(client.get("/").text, wi.id)
    assert "Tests failed after step 1" in card
    assert 'data-action="revert-step"' in card and 'data-action="retry-step"' in card


def test_chain_stops_on_failed_second_step_and_continue_resumes(
    db_conn, settings, temp_git_repo, monkeypatch
) -> None:
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta", "Gamma"], test_command=PASS_CMD)
    flaky = ScriptedAdapter(idle={"Beta"})
    _use_adapter(monkeypatch, flaky)
    client = _client(settings)
    client.get("/")
    _post(client, f"/work-items/{wi.id}/implement-plan", json=True)
    tsvc = TaskService(db_conn)
    assert tsvc.get_task(tasks[0].id).status == TaskStatus.DONE
    assert tsvc.get_task(tasks[1].id).status == TaskStatus.OPEN
    assert tsvc.get_task(tasks[2].id).status == TaskStatus.OPEN
    assert flaky.seen == ["Alpha", "Beta"]

    # Card: progress, Retry for the failed step, state-aware hint.
    html = client.get("/").text
    card = _card(html, wi.id)
    assert "1 of 3 steps done" in card
    assert 'data-action="retry-step"' in card and "Retry step" in card
    assert 'data-action="run-step"' in card
    assert "Step 2 failed: Agent made no changes for step 2." in card
    assert 'data-action="to-review"' in card  # manual move stays available
    # Inspector shows FAILED + the error.
    assert 'class="run-status-chip failed"' in html
    assert "Agent made no changes for step 2." in html
    assert "Step 2: Beta" in html

    # Fix the model, Continue -> chain re-enters at the failed step and finishes.
    good = ScriptedAdapter()
    _use_adapter(monkeypatch, good)
    _post(client, f"/work-items/{wi.id}/implement-plan", json=True)
    assert good.seen == ["Beta", "Gamma"]
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW


def _card(html: str, wi_id: int) -> str:
    start = html.index(f'id="wi-card-{wi_id}"')
    return html[start : html.index("</article>", start)]


def test_card_shows_continue_and_running_hint(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta"])
    adapter = ScriptedAdapter()
    _use_adapter(monkeypatch, adapter)
    client = _client(settings)
    client.get("/")
    client.app.state.worker = FakeWorker()
    _post(client, f"/work-items/{wi.id}/implement-plan", json=True)
    card = _card(client.get("/").text, wi.id)
    assert "0 of 2 steps done" in card
    assert "Step 1 of 2 queued" in card
    assert 'data-action="run-step"' not in card  # no step buttons while a run is active

    _drain_worker(db_conn, settings, adapter, limit=1)  # run 1 done, run 2 queued
    _drain_worker(db_conn, settings, ScriptedAdapter(idle={"Beta"}))  # run 2 fails: no changes
    card = _card(client.get("/").text, wi.id)
    assert "1 of 2 steps done" in card
    assert "Retry step" in card


def test_card_continue_button_when_partially_done_and_idle(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta"], status="IN_PROGRESS")
    _use_adapter(monkeypatch, ScriptedAdapter())
    client = _client(settings)
    client.get("/")
    _post(client, f"/work-items/{wi.id}/tasks/{tasks[0].id}/run", json=True)
    card = _card(client.get("/").text, wi.id)
    assert "1 of 2 steps done. Continue implementing" in card
    assert 'data-action="continue"' in card
    assert 'data-action="run-step"' in card


def test_run_step_while_active_returns_toast_not_error(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta"])
    _use_adapter(monkeypatch, ScriptedAdapter())
    client = _client(settings)
    client.get("/")
    client.app.state.worker = FakeWorker()
    _post(client, f"/work-items/{wi.id}/implement-plan", json=True)
    resp = _post(
        client,
        f"/work-items/{wi.id}/tasks/{tasks[1].id}/run",
        {"return_to": f"/?view=workstation&wi={wi.id}"},
    )
    assert resp.status_code == 303
    assert "tk=warn" in resp.headers["location"]
    assert len(_runs(db_conn, wi.id)) == 1


def test_resumed_run_keeps_task_and_chain_marker(db_conn, settings, temp_git_repo) -> None:
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha"], status="IN_PROGRESS")
    svc = RunService(db_conn, settings=settings)
    from app.services.step_chain import StepChainService

    run = StepChainService(db_conn, settings).enqueue_task_run(
        svc, wi.id, tasks[0].id, chain=True, start_immediately=True
    )
    db_conn.execute("UPDATE runs SET status = 'PAUSED_ON_USER' WHERE id = ?", (run.id,))
    db_conn.commit()
    resumed = svc.submit_answer_and_resume(run.id, "yes")
    assert resumed.task_id == tasks[0].id
    assert CHAIN_MARKER in resumed.prompt_text


# --- Review guard + empty diff state -----------------------------------------------------------


def test_move_to_review_refused_when_branch_has_no_changes(db_conn, settings, temp_git_repo) -> None:
    _, wi, _ = _setup(db_conn, settings, temp_git_repo, ["Alpha"], status="IN_PROGRESS")
    WorktreeService(db_conn, settings).ensure_worktree(wi.id)
    client = _client(settings)
    client.get("/")
    resp = _post(
        client,
        f"/work-items/{wi.id}/transition",
        {
            "to_status": "READY_FOR_REVIEW",
            "actor": "human",
            "flexible": "true",
            "return_to": f"/?view=workstation&wi={wi.id}",
            "toast": "x",
        },
    )
    assert resp.status_code == 303
    loc = resp.headers["location"]
    assert "tk=warn" in loc and "Nothing+to+review" in loc
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.IN_PROGRESS

    jresp = _post(
        client,
        f"/work-items/{wi.id}/transition",
        {"to_status": "READY_FOR_REVIEW", "actor": "human", "flexible": "true"},
        json=True,
    )
    assert jresp.status_code == 409
    assert "Nothing to review" in jresp.json()["detail"]
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.IN_PROGRESS


def test_move_to_review_allowed_with_uncommitted_changes(db_conn, settings, temp_git_repo) -> None:
    _, wi, _ = _setup(db_conn, settings, temp_git_repo, ["Alpha"], status="IN_PROGRESS")
    item = WorktreeService(db_conn, settings).ensure_worktree(wi.id)
    (Path(item.worktree_path) / "new.txt").write_text("hi\n", encoding="utf-8")
    c = _client(settings)
    c.get("/")
    resp = _post(
        c,
        f"/work-items/{wi.id}/transition",
        {"to_status": "READY_FOR_REVIEW", "actor": "human", "flexible": "true"},
        json=True,
    )
    assert resp.status_code == 200
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW


def test_empty_diff_panel_shows_explicit_empty_state(db_conn, settings, temp_git_repo) -> None:
    _, wi, _ = _setup(db_conn, settings, temp_git_repo, ["Alpha"], status="READY_FOR_REVIEW")
    item = WorktreeService(db_conn, settings).ensure_worktree(wi.id)
    c = _client(settings)
    html = c.get("/").text
    panel = html[html.index(f'id="work-item-diff-{wi.id}"') :]
    assert "data-empty-diff" in panel
    assert f"No changes on branch" in panel and item.branch_name in panel
    assert "Run or retry a step first." in panel


# --- per-step verification, destructive-change guard, revert, accordion ----------------------------------


class SharedFileAdapter(CodingAgentAdapter):
    """Every non-idle step appends its title to shared.txt, so later steps depend on earlier ones."""

    def __init__(self, idle: set[str] = frozenset()) -> None:
        self.idle = set(idle)
        self.seen: list[str] = []

    @property
    def name(self) -> str:
        return "noop"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        m = re.search(r"Execute Task #(\d+): ([^\n]*)", request.prompt_text or "")
        title = m.group(2).strip() if m else "fallback"
        self.seen.append(title)
        if title not in self.idle:
            f = Path(request.working_directory) / "shared.txt"
            old = f.read_text(encoding="utf-8") if f.exists() else ""
            f.write_text(old + f"{title}\n", encoding="utf-8")
        return AgentRunResult(summary_text=f"did {title}", assistant_messages=[f"did {title}"], model_name="fake")


class RewriteAdapter(CodingAgentAdapter):
    """Replaces big.py wholesale with a stub (the real-world failure this guard exists for)."""

    seen: list[str] = []

    @property
    def name(self) -> str:
        return "noop"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        m = re.search(r"Execute Task #(\d+): ([^\n]*)", request.prompt_text or "")
        self.seen.append(m.group(2).strip() if m else "?")
        (Path(request.working_directory) / "big.py").write_text("class Stub:\n    pass\n", encoding="utf-8")
        return AgentRunResult(summary_text="rewrote", assistant_messages=["rewrote"], model_name="fake")


def _wt(db_conn, wi_id: int) -> Path:
    return Path(WorkItemService(db_conn).get_work_item(wi_id).worktree_path)


def _head(wt: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=wt, capture_output=True, text=True, shell=False, check=True
    ).stdout.strip()


def _three_step_state(db_conn, settings, temp_git_repo, monkeypatch):
    """Steps 1 and 2 done and committed (shared.txt), step 3 idle -> FAILED; work item stays IN_PROGRESS."""
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta", "Gamma"])
    adapter = SharedFileAdapter(idle={"Gamma"})
    _use_adapter(monkeypatch, adapter)
    client = _client(settings)
    client.get("/")
    _post(client, f"/work-items/{wi.id}/implement-plan", json=True)
    assert adapter.seen == ["Alpha", "Beta", "Gamma"]
    wt = _wt(db_conn, wi.id)
    assert (wt / "shared.txt").read_text(encoding="utf-8") == "Alpha\nBeta\n"
    return wi, tasks, wt, client


def test_destructive_step_is_flagged_committed_and_stops_chain(
    db_conn, settings, temp_git_repo, monkeypatch
) -> None:
    (temp_git_repo / "big.py").write_text("".join(f"line_{i} = {i}\n" for i in range(20)), encoding="utf-8")
    subprocess.run(["git", "add", "big.py"], cwd=temp_git_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add big"], cwd=temp_git_repo, check=True, capture_output=True)
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta"])
    adapter = RewriteAdapter()
    adapter.seen = []
    _use_adapter(monkeypatch, adapter)
    client = _client(settings)
    client.get("/")
    _post(client, f"/work-items/{wi.id}/implement-plan", json=True)

    assert adapter.seen == ["Alpha"]  # chain stopped for the human to decide
    run = _runs(db_conn, wi.id)[0]
    assert run["status"] == "FAILED"
    assert "Step 1 rewrote big.py (removed 20 of 20 lines)" in run["error_message"]
    assert TaskService(db_conn).get_task(tasks[0].id).status == TaskStatus.OPEN
    assert "Task #1: Alpha" in _git_log(str(_wt(db_conn, wi.id)))  # kept, not auto-reverted
    card = _card(client.get("/").text, wi.id)
    assert 'data-warning="step-1"' in card and "removed 20 of 20 lines" in card
    assert 'data-action="revert-step"' in card


def test_small_edits_do_not_trip_the_destructive_guard(db_conn, settings, temp_git_repo) -> None:
    from app.services.step_chain import DESTRUCTIVE_MIN_LINES, StepChainService

    assert 0 < DESTRUCTIVE_MIN_LINES
    (temp_git_repo / "big.py").write_text("".join(f"l{i} = {i}\n" for i in range(20)), encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=temp_git_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "big"], cwd=temp_git_repo, check=True, capture_output=True)
    lines = (temp_git_repo / "big.py").read_text(encoding="utf-8").splitlines()
    (temp_git_repo / "big.py").write_text("\n".join(lines[:15] + ["x = 1"] * 5) + "\n", encoding="utf-8")  # 25% removed
    subprocess.run(["git", "commit", "-am", "edit"], cwd=temp_git_repo, check=True, capture_output=True)
    assert StepChainService.destructive_changes(temp_git_repo) == []


def test_tests_run_after_every_changed_step_and_not_twice_at_the_end(
    db_conn, settings, temp_git_repo, monkeypatch
) -> None:
    calls: list[int] = []
    real = WorktreeService.run_worktree_tests

    def _spy(self, work_item_id, **kw):
        calls.append(work_item_id)
        return real(self, work_item_id, **kw)

    monkeypatch.setattr(WorktreeService, "run_worktree_tests", _spy)
    _, wi, _ = _setup(db_conn, settings, temp_git_repo, ["Alpha", "Beta", "Gamma"], test_command=PASS_CMD)
    _use_adapter(monkeypatch, ScriptedAdapter())
    client = _client(settings)
    client.get("/")
    _post(client, f"/work-items/{wi.id}/implement-plan", json=True)
    assert len(calls) == 3  # one per step; the final all-done check reuses the last passing run
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW


def test_revert_step_restores_content_and_reopens_task(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    wi, tasks, wt, client = _three_step_state(db_conn, settings, temp_git_repo, monkeypatch)
    resp = _post(client, f"/work-items/{wi.id}/tasks/{tasks[1].id}/revert", json=True)
    assert resp.status_code == 200, resp.text
    assert (wt / "shared.txt").read_text(encoding="utf-8") == "Alpha\n"
    assert TaskService(db_conn).get_task(tasks[1].id).status == TaskStatus.OPEN
    assert TaskService(db_conn).get_task(tasks[0].id).status == TaskStatus.DONE
    assert 'Revert "Task #2: Beta"' in _git_log(str(wt))
    status = subprocess.run(["git", "status", "--porcelain"], cwd=wt, capture_output=True, text=True, shell=False)
    assert status.stdout.strip() == ""
    # The step is open again (no stale Revert button for it) while step 1 can still be reverted.
    card = _card(client.get("/").text, wi.id)
    assert f'/tasks/{tasks[1].id}/revert"' not in card
    assert f'/tasks/{tasks[0].id}/revert"' in card


def test_revert_of_step_that_later_steps_depend_on_is_aborted_cleanly(
    db_conn, settings, temp_git_repo, monkeypatch
) -> None:
    wi, tasks, wt, client = _three_step_state(db_conn, settings, temp_git_repo, monkeypatch)
    head = _head(wt)
    resp = _post(client, f"/work-items/{wi.id}/tasks/{tasks[0].id}/revert", json=True)
    assert resp.status_code == 409
    assert "later steps" in resp.json()["detail"]
    assert _head(wt) == head
    assert (wt / "shared.txt").read_text(encoding="utf-8") == "Alpha\nBeta\n"
    pending = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "REVERT_HEAD"], cwd=wt, capture_output=True, text=True, shell=False
    )
    assert pending.returncode != 0  # no revert left in progress
    status = subprocess.run(["git", "status", "--porcelain"], cwd=wt, capture_output=True, text=True, shell=False)
    assert status.stdout.strip() == ""
    assert TaskService(db_conn).get_task(tasks[0].id).status == TaskStatus.DONE


def test_revert_refused_when_worktree_dirty(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    wi, tasks, wt, client = _three_step_state(db_conn, settings, temp_git_repo, monkeypatch)
    (wt / "scratch.txt").write_text("uncommitted\n", encoding="utf-8")
    head = _head(wt)
    resp = _post(client, f"/work-items/{wi.id}/tasks/{tasks[1].id}/revert", json=True)
    assert resp.status_code == 409 and "uncommitted" in resp.json()["detail"]
    assert _head(wt) == head
    assert (wt / "scratch.txt").exists()


def test_revert_refused_while_a_write_run_is_active(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    from app.services import ConflictError
    from app.services.step_chain import StepChainService

    wi, tasks, wt, client = _three_step_state(db_conn, settings, temp_git_repo, monkeypatch)
    svc = StepChainService(db_conn, settings)
    svc.enqueue_task_run(
        RunService(db_conn, settings=settings), wi.id, tasks[2].id, chain=False, start_immediately=False
    )
    with pytest.raises(ConflictError, match="write run"):
        svc.revert_step(wi.id, tasks[1].id)


def test_revert_all_steps_newest_first_and_never_uses_destructive_git(
    db_conn, settings, temp_git_repo, monkeypatch
) -> None:
    wi, tasks, wt, client = _three_step_state(db_conn, settings, temp_git_repo, monkeypatch)
    import app.services.git_info as git_info

    argvs: list[list[str]] = []
    real_run = subprocess.run

    def _spy(args, *a, **kw):
        argvs.append(list(args))
        return real_run(args, *a, **kw)

    monkeypatch.setattr(git_info.subprocess, "run", _spy)
    resp = _post(client, f"/work-items/{wi.id}/revert-all-steps", json=True)
    assert resp.status_code == 200, resp.text
    assert not (wt / "shared.txt").exists()
    assert all(TaskService(db_conn).get_task(t.id).status == TaskStatus.OPEN for t in tasks)
    log = _git_log(str(wt)).splitlines()
    # git log is newest-first: step 2 was reverted first, so its revert commit sits below step 1's.
    assert log.index('Revert "Task #1: Alpha"') < log.index('Revert "Task #2: Beta"')
    subcommands = {a[a.index("git") + 1] if a[0] != "git" else a[1] for a in argvs if "git" in a[0]}
    assert "revert" in subcommands
    assert not subcommands & {"reset", "merge", "rebase", "push", "clean", "checkout", "branch"}
    assert not any("--hard" in a or "-f" in a or "--force" in a for a in argvs)
    # A second call has nothing left to revert -> refused politely
    again = _post(client, f"/work-items/{wi.id}/revert-all-steps", json=True)
    assert again.status_code == 409


def test_revert_requires_task_of_the_work_item(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    wi, tasks, wt, client = _three_step_state(db_conn, settings, temp_git_repo, monkeypatch)
    resp = _post(client, f"/work-items/{wi.id}/tasks/99999/revert", json=True)
    assert resp.status_code == 404


def test_revert_redirect_follows_return_to_with_toast(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    wi, tasks, wt, client = _three_step_state(db_conn, settings, temp_git_repo, monkeypatch)
    resp = _post(
        client,
        f"/work-items/{wi.id}/tasks/{tasks[1].id}/revert",
        {"return_to": f"/?view=workstation&wi={wi.id}", "toast": "reverted"},
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith(f"/?view=workstation&wi={wi.id}&toast=")
    (wt / "scratch.txt").write_text("dirty\n", encoding="utf-8")
    refused = _post(
        client,
        f"/work-items/{wi.id}/tasks/{tasks[0].id}/revert",
        {"return_to": f"/?view=workstation&wi={wi.id}", "toast": "reverted"},
    )
    assert refused.status_code == 303 and "tk=warn" in refused.headers["location"]


def test_card_accordion_collapsed_summary_and_expanded_checklist(
    db_conn, settings, temp_git_repo, monkeypatch
) -> None:
    wi, tasks, wt, client = _three_step_state(db_conn, settings, temp_git_repo, monkeypatch)
    card = _card(client.get("/").text, wi.id)
    body = card.index('class="wf-card-body"')
    # Collapsed part: labelled toggle, stepper, one-line summary and the next-action row.
    head = card[:body]
    assert "Details" in head and 'class="wf-toggle"' in head
    assert 'class="wf-stepper' in head and 'class="wf-next"' in head
    assert "2 of 3 steps done \u00b7 step 3 failed" in head
    assert 'class="wf-steplist"' not in head and "data-steps-for" not in head
    # Expanded part: the single step checklist with per-step actions.
    expanded = card[body:]
    assert expanded.count('data-steps-for="') == 1
    assert 'data-action="revert-step"' in expanded and 'data-action="retry-step"' in expanded
    assert 'data-action="revert-all"' in head and 'data-confirm-click="Click again to confirm"' in head
    assert "confirm(" not in head.split('data-action="revert-all"')[1][:200]
    assert 'data-action="retry-failed"' in head  # retry reachable without expanding


# -- step state after revert ------------------------------------------------------------------
def test_revert_all_clears_failed_state_and_shows_continue(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    from urllib.parse import unquote_plus

    wi, tasks, wt, client = _three_step_state(db_conn, settings, temp_git_repo, monkeypatch)
    card = _card(client.get("/").text, wi.id)
    assert 'data-hint="failed"' in card  # step 3 failed (no change)
    resp = _post(
        client,
        f"/work-items/{wi.id}/revert-all-steps",
        {"return_to": f"/?view=workstation&wi={wi.id}", "toast": "generic"},
    )
    assert resp.status_code == 303
    loc = resp.headers["location"]
    assert loc.startswith(f"/?view=workstation&wi={wi.id}&toast=") and "generic" not in loc
    assert "Reverted 2 step(s)" in unquote_plus(loc)
    card = _card(client.get("/").text, wi.id)
    assert 'data-hint="failed"' not in card and 'data-action="retry-failed"' not in card
    assert "0 of 3 steps done. Continue implementing." in card
    assert 'data-action="continue"' in card
    assert 'data-state="failed"' not in card


def test_single_step_revert_resets_only_that_step(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    wi, tasks, wt, client = _three_step_state(db_conn, settings, temp_git_repo, monkeypatch)
    # Step 3 failed (no commit). Reverting step 2 must leave step 3 failed and step 1 done.
    assert _post(client, f"/work-items/{wi.id}/tasks/{tasks[1].id}/revert", json=True).status_code == 200
    card = _card(client.get("/").text, wi.id)
    assert f'data-step="{tasks[2].id}" data-state="failed"' in card
    assert f'data-step="{tasks[1].id}" data-state="open"' in card
    assert f'data-step="{tasks[0].id}" data-state="done"' in card


def test_new_failure_after_revert_is_shown_again(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    wi, tasks, wt, client = _three_step_state(db_conn, settings, temp_git_repo, monkeypatch)
    assert _post(client, f"/work-items/{wi.id}/revert-all-steps", json=True).status_code == 200
    # Re-run step 3 with an adapter that changes nothing -> a NEW failure after the revert.
    _use_adapter(monkeypatch, ScriptedAdapter(idle={"Gamma"}))
    assert _post(client, f"/work-items/{wi.id}/tasks/{tasks[2].id}/run", json=True).status_code in (200, 201)
    card = _card(client.get("/").text, wi.id)
    assert f'data-step="{tasks[2].id}" data-state="failed"' in card
    assert 'data-hint="failed"' in card
