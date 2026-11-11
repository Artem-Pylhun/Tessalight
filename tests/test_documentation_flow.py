"""Documentation on review: proposals, idempotency, approve-all, auto-approve, stale-note context handling."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import re
import sqlite3
import subprocess

from fastapi.testclient import TestClient
import pytest

from app.agents.base import AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.cli import main as cli_main
from app.config import Settings
from app.db import init_db
from app.main import create_app
from app.models import ActorType, ApprovalStatus, ProposalType, WorkItemStatus
from app.repositories.approvals import ApprovalRepository
from app.services.approvals import ApprovalService
from app.services.context_packer import ContextPacker
from app.services.documentation import DocumentationService
from app.services.projects import ProjectService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService

PROJECT_DIR = "Projects/Docs"
EPISODE_RE = re.compile(rf"^{PROJECT_DIR}/Episodes/\d{{4}}-\d{{2}}-\d{{2}}-wi-(\d+)-[a-z0-9-]+\.md$")


class WritingAdapter(CodingAgentAdapter):
    """Creates one file per step so every step commits."""

    @property
    def name(self) -> str:
        return "noop"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        m = re.search(r"Execute Task #(\d+): ([^\n]*)", request.prompt_text or "")
        title = m.group(2).strip() if m else "fallback"
        safe = re.sub(r"\W+", "_", title)
        (Path(request.working_directory) / f"{safe}.txt").write_text(f"{title}\n", encoding="utf-8")
        return AgentRunResult(summary_text=f"did {title}", assistant_messages=[f"did {title}"], model_name="fake")


def _client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")


def _post(client: TestClient, url: str, data: dict[str, str] | None = None, *, json_: bool = False):
    headers = {"Origin": f"http://127.0.0.1:{client.base_url.port}"}
    if json_:
        headers["Accept"] = "application/json"
    return client.post(url, data=data or {}, headers=headers, follow_redirects=False)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Tester", "-c", "user.email=t@local", *args],
        cwd=str(cwd), shell=False, capture_output=True, text=True, check=True,
    )


def _register(conn: sqlite3.Connection, settings: Settings, **kw):
    return ProjectService(conn, settings).register_project(
        name="Docs",
        repo_path="$CODE_ROOT/alpha-app",
        obsidian_path=PROJECT_DIR,
        preferred_adapter="noop",
        focus=True,
        **kw,
    )


def _review_item(conn: sqlite3.Connection, settings: Settings, project, *, title: str = "Add login"):
    """Work item with a worktree and one committed file, still IN_PROGRESS (not yet in review)."""
    wi_svc = WorkItemService(conn)
    wi = WorktreeService(conn, settings).ensure_worktree(
        wi_svc.create_work_item(project_id=project.id, title=title, description="Let users log in.").id
    )
    wt = Path(wi.worktree_path)  # type: ignore[arg-type]
    (wt / "login.py").write_text("def login():\n    return True\n", encoding="utf-8")
    _git(wt, "add", "login.py")
    _git(wt, "commit", "-m", "Task #1: Add login")
    TaskService(conn).create_task(project_id=project.id, work_item_id=wi.id, title="Add login")
    wi_svc.transition_status(wi.id, WorkItemStatus.READY, actor=ActorType.HUMAN)
    wi_svc.transition_status(wi.id, WorkItemStatus.IN_PROGRESS, actor=ActorType.HUMAN)
    return wi


def _to_review_via_route(client: TestClient, wi_id: int):
    client.get("/")
    return _post(
        client,
        f"/work-items/{wi_id}/transition",
        {"to_status": "READY_FOR_REVIEW", "actor": "human", "flexible": "true"},
        json_=True,
    )


def _note_approvals(conn: sqlite3.Connection, wi_id: int, status: str | None = None) -> list[sqlite3.Row]:
    sql = "SELECT * FROM approvals WHERE work_item_id = ? AND proposal_type = 'write_obsidian_note'"
    args: list[object] = [wi_id]
    if status:
        sql += " AND status = ?"
        args.append(status)
    return conn.execute(sql + " ORDER BY id", args).fetchall()


def _rel(row: sqlite3.Row) -> str:
    return json.loads(row["payload_json"])["rel_path"]


# --- proposals on entering review -----------------------------------------------------------


def test_human_transition_creates_episode_and_project_note_proposals(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    wi = _review_item(db_conn, settings, proj)
    resp = _to_review_via_route(_client(settings), wi.id)
    assert resp.status_code == 200

    rows = _note_approvals(db_conn, wi.id, "PENDING")
    paths = sorted(_rel(r) for r in rows)
    assert f"{PROJECT_DIR}/Overview.md" in paths
    episodes = [p for p in paths if EPISODE_RE.match(p)]
    assert len(episodes) == 1 and int(EPISODE_RE.match(episodes[0]).group(1)) == wi.id
    assert len(paths) == 2  # a tiny repo yields no Decisions/Findings
    assert all(r["work_item_id"] == wi.id for r in rows)


def test_step_chain_path_creates_the_same_proposals(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    proj = _register(db_conn, settings, test_command='python -c "import sys; sys.exit(0)"')
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(project_id=proj.id, title="Chain docs", kind="feature")
    wi_svc.transition_status_flexible(wi.id, "READY")
    for t in ("Alpha", "Beta"):
        TaskService(db_conn).create_task(project_id=proj.id, work_item_id=wi.id, title=t)
    monkeypatch.setattr(
        "app.api.routes_runs.build_adapter_for_run", lambda name, settings, run_id: WritingAdapter()
    )
    c = _client(settings)
    c.get("/")
    assert _post(c, f"/work-items/{wi.id}/implement-plan", json_=True).status_code == 201
    assert wi_svc.get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW

    rows = _note_approvals(db_conn, wi.id, "PENDING")
    assert any(EPISODE_RE.match(_rel(r)) for r in rows)
    assert any(_rel(r) == f"{PROJECT_DIR}/Overview.md" for r in rows)

    episode = next(json.loads(r["payload_json"]) for r in rows if EPISODE_RE.match(_rel(r)))
    body = episode["content"]
    assert body.startswith("---\nsource: tessella-generated\nwork_item: %d\ngenerated_at: " % wi.id)
    assert "Chain docs" in body and "## Steps" in body
    assert "[DONE] Alpha" in body and "[DONE] Beta" in body
    assert re.search(r"Alpha — `[0-9a-f]{7,}`", body)  # step with commit short SHA
    assert "`Alpha.txt` (+1 / -0)" in body  # files changed with +/-
    assert "## Latest test result" in body and "passed" in body
    assert "Run #" in body and "`noop`" in body  # runs and adapters
    assert "## Status timeline" in body and "READY_FOR_REVIEW" in body
    assert "Open review comments: 0" in body


def test_episode_lists_reverted_and_failed_steps_with_reasons(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    wi = _review_item(db_conn, settings, proj)
    wt = Path(WorkItemService(db_conn).get_work_item(wi.id).worktree_path)  # type: ignore[arg-type]
    _git(wt, "revert", "--no-edit", "HEAD")
    tid = db_conn.execute("SELECT id FROM tasks WHERE work_item_id = ?", (wi.id,)).fetchone()["id"]
    # the revert commit subject is `Revert "Task #1: ..."`; point the task id at it
    _git(wt, "commit", "--amend", "-m", f'Revert "Task #{tid}: Add login"')
    db_conn.execute(
        "INSERT INTO runs (project_id, work_item_id, task_id, workflow_type, execution_mode, status, "
        "adapter_name, error_message, created_at) VALUES (?, ?, ?, 'continue', 'WORKSPACE_WRITE', 'FAILED', "
        "'noop', 'Tests failed after step 1: assert 1 == 2', '2026-01-01T00:00:00Z')",
        (proj.id, wi.id, tid),
    )
    db_conn.commit()
    body = DocumentationService(db_conn, settings).build_episode_body(
        WorkItemService(db_conn).get_work_item(wi.id), proj
    )
    section = body.split("## Reverted, failed or test-failed steps")[1].split("##")[0]
    assert "was reverted" in section
    assert "tests failed" in section and "assert 1 == 2" in section


def test_reentering_review_refreshes_pending_proposals_without_duplicates(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    wi = _review_item(db_conn, settings, proj)
    svc = DocumentationService(db_conn, settings)
    first = svc.propose_for_work_item(wi.id)
    ids = sorted(a.id for a in first)
    assert len(ids) == 2

    TaskService(db_conn).create_task(project_id=proj.id, work_item_id=wi.id, title="Extra step zeta")
    second = svc.propose_for_work_item(wi.id)
    assert sorted(a.id for a in second) == ids
    assert len(_note_approvals(db_conn, wi.id, "PENDING")) == 2
    assert len(_note_approvals(db_conn, wi.id)) == 2
    episode = next(a for a in second if EPISODE_RE.match(json.loads(a.payload_json)["rel_path"]))
    assert "Extra step zeta" in json.loads(episode.payload_json)["content"]


def test_unchanged_notes_produce_no_proposal(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    wi = _review_item(db_conn, settings, proj)
    svc = DocumentationService(db_conn, settings)
    svc.propose_for_work_item(wi.id)
    result = svc.approve_all_notes(wi.id)
    assert len(result.approved) == 2 and not result.failed
    assert svc.propose_for_work_item(wi.id) == []
    assert _note_approvals(db_conn, wi.id, "PENDING") == []


def test_obsolete_boilerplate_gets_stub_proposal_never_deleted(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    folder = settings.vault_root / PROJECT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    old_dec = "# Docs — Architectural Decisions\n\nPolyglot Local-First boilerplate\n"
    old_find = "# Docs — Findings & Prerequisites\n\nOld boilerplate\n"
    (folder / "Decisions.md").write_text(old_dec, encoding="utf-8")
    (folder / "Findings.md").write_text(old_find, encoding="utf-8")
    wi = _review_item(db_conn, settings, proj)
    svc = DocumentationService(db_conn, settings)
    svc.propose_for_work_item(wi.id)

    by_path = {_rel(r): json.loads(r["payload_json"]) for r in _note_approvals(db_conn, wi.id, "PENDING")}
    for name, word in (("Decisions", "decisions"), ("Findings", "findings")):
        payload = by_path[f"{PROJECT_DIR}/{name}.md"]
        assert f"# Docs — {name}" in payload["content"]
        assert f"No {word} detected by the latest scan (" in payload["content"]
        assert "source: tessella-scan" in payload["content"]
        assert payload["expected_sha256"]
    # nothing deleted or touched before approval
    assert (folder / "Decisions.md").read_text(encoding="utf-8") == old_dec
    result = svc.approve_all_notes(wi.id)
    assert not result.failed
    assert "No decisions detected" in (folder / "Decisions.md").read_text(encoding="utf-8")
    assert (folder / "Findings.md").exists()
    # an already-stubbed note is not proposed again
    assert [a for a in svc.propose_for_work_item(wi.id) if "Decisions.md" in a.payload_json] == []


def test_no_vault_means_no_proposals(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    wi = _review_item(db_conn, settings, proj)
    no_vault = dataclasses.replace(settings, vault_root=None)
    assert DocumentationService(db_conn, no_vault).propose_for_work_item(wi.id) == []


# --- approve all notes ---------------------------------------------------------------------


def test_approve_notes_route_only_notes_exactly_once_and_atomic_write(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    wi = _review_item(db_conn, settings, proj)
    c = _client(settings)
    _to_review_via_route(c, wi.id)
    plan = ApprovalService(db_conn, vault_root=settings.vault_root).propose(
        project_id=proj.id,
        proposal_type=ProposalType.PROPOSE_PLAN,
        payload={"title": "Replan", "steps": [{"title": "One"}]},
        work_item_id=wi.id,
    )

    back = f"/?view=workstation&wi={wi.id}"
    resp = _post(c, f"/work-items/{wi.id}/approve-notes", {"return_to": back})
    assert resp.status_code == 303
    assert resp.headers["location"].startswith(back + "&toast=")
    assert "2+notes+written" in resp.headers["location"]

    assert ApprovalService(db_conn, vault_root=settings.vault_root).get_approval(plan.id).status == ApprovalStatus.PENDING
    assert _note_approvals(db_conn, wi.id, "PENDING") == []
    folder = settings.vault_root / PROJECT_DIR
    assert (folder / "Overview.md").read_text(encoding="utf-8").startswith("---\nsource: tessella-scan\n---")
    episodes = list((folder / "Episodes").glob("*.md"))
    assert len(episodes) == 1
    assert not list(folder.rglob("*.tmp"))  # atomic write leaves no temp file behind
    n_notes = db_conn.execute("SELECT COUNT(*) FROM notes WHERE work_item_id = ?", (wi.id,)).fetchone()[0]
    assert n_notes == 2

    again = _post(c, f"/work-items/{wi.id}/approve-notes", {"return_to": back})
    assert again.status_code == 303 and "no+pending+notes" in again.headers["location"]
    assert db_conn.execute("SELECT COUNT(*) FROM notes WHERE work_item_id = ?", (wi.id,)).fetchone()[0] == 2


def test_approve_notes_reports_drift_and_path_escape_per_note(db_conn, settings, temp_git_repo, tmp_path) -> None:
    proj = _register(db_conn, settings)
    wi = _review_item(db_conn, settings, proj)
    c = _client(settings)
    _to_review_via_route(c, wi.id)
    # human edits Overview in the vault after the proposal -> SHA drift for that note only
    folder = settings.vault_root / PROJECT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "Overview.md").write_text("# hand edited\n", encoding="utf-8")
    # a crafted proposal that escapes the vault root is inserted below the validation layer
    bad = ApprovalRepository(db_conn).create(
        project_id=proj.id,
        proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
        payload_json=json.dumps({"rel_path": "../escape.md", "content": "pwn", "expected_sha256": ""}),
        work_item_id=wi.id,
    )
    db_conn.commit()

    resp = _post(c, f"/work-items/{wi.id}/approve-notes", json_=True)
    assert resp.status_code == 207
    data = resp.json()
    failed_ids = {f["approval_id"] for f in data["failed"]}
    assert bad.id in failed_ids and len(failed_ids) == 2 and len(data["approved"]) == 1
    assert not (tmp_path / "escape.md").exists() and not (settings.vault_root.parent / "escape.md").exists()
    assert (folder / "Overview.md").read_text(encoding="utf-8") == "# hand edited\n"
    # failed notes stay pending (nothing half-claimed)
    assert {r["id"] for r in _note_approvals(db_conn, wi.id, "PENDING")} == failed_ids

    html_resp = _post(c, f"/work-items/{wi.id}/approve-notes", {"return_to": "/"})
    assert "tk=error" in html_resp.headers["location"]


def test_crafted_escape_path_is_rejected_at_proposal_time(db_conn, settings, temp_git_repo) -> None:
    from app.services import SecurityViolationError, ValidationError

    proj = _register(db_conn, settings)
    svc = ApprovalService(db_conn, vault_root=settings.vault_root)
    for rel in ("../escape.md", ".obsidian/x.md", "Projects/Docs/../../../x.md", "Projects/Docs/.hidden.md"):
        with pytest.raises((SecurityViolationError, ValidationError)):
            svc.propose(
                project_id=proj.id,
                proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
                payload={"rel_path": rel, "content": "x"},
            )


# --- card UI ---------------------------------------------------------------------------------


def _card(html: str, wi_id: int) -> str:
    start = html.index(f'id="wi-card-{wi_id}"')
    return html[start : html.index("</article>", start)]


def test_card_shows_pending_docs_buttons_and_done_reminder(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    wi = _review_item(db_conn, settings, proj)
    c = _client(settings)
    _to_review_via_route(c, wi.id)

    card = _card(c.get("/").text, wi.id)
    assert "Documentation: 2 note updates pending" in card
    assert f"/work-items/{wi.id}/approve-notes" in card and "Approve all notes" in card
    assert "Review notes" in card
    assert 'data-docs-body-for="%d"' % wi.id in card  # Documentation section: per-note approve/reject
    assert "Tessella-generated episode" in card and "Tessella scan refresh" in card
    assert f"/approvals/" in card and "Draft change summary (agent)" in card
    # note proposals are not duplicated as generic inline "Needs your decision" rows
    assert "Needs your decision" not in card

    # DONE (human confirmed) with notes still pending keeps the block with a reminder
    WorkItemService(db_conn).transition_status(wi.id, WorkItemStatus.DONE, actor=ActorType.HUMAN)
    done_card = _card(c.get("/").text, wi.id)
    assert "2 documentation updates still pending" in done_card
    assert "Approve all notes" in done_card
    assert "Draft change summary (agent)" not in done_card


def test_merge_confirm_toast_mentions_pending_documentation(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    wi = _review_item(db_conn, settings, proj)
    c = _client(settings)
    _to_review_via_route(c, wi.id)
    assert wi.branch_name
    _git(temp_git_repo, "merge", "--no-ff", wi.branch_name, "-m", "human merge")
    back = f"/?view=workstation&wi={wi.id}"
    resp = _post(c, f"/work-items/{wi.id}/merge", {"actor": "human", "return_to": back, "toast": "x"})
    assert resp.status_code == 303
    loc = resp.headers["location"]
    assert "documentation+updates+still+pending" in loc and "tk=warn" in loc
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.DONE


# --- auto-approve ------------------------------------------------------------------------------


def test_auto_approve_on_writes_generated_notes_with_system_audit(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    ProjectService(db_conn, settings).update_project(proj.id, auto_approve_generated_notes=True)
    wi = _review_item(db_conn, settings, proj)
    c = _client(settings)
    _to_review_via_route(c, wi.id)

    assert _note_approvals(db_conn, wi.id, "PENDING") == []
    approved = _note_approvals(db_conn, wi.id, "APPROVED")
    assert len(approved) == 2
    assert all(r["reviewer_note"] == "[system] auto-approved: project setting" for r in approved)
    folder = settings.vault_root / PROJECT_DIR
    assert (folder / "Overview.md").exists() and len(list((folder / "Episodes").glob("*.md"))) == 1
    events = WorkItemService(db_conn).list_events(wi.id)
    assert any(e.actor == ActorType.SYSTEM and "auto-written" in e.detail_json for e in events)

    card = _card(c.get("/").text, wi.id)
    assert "2 notes updated automatically" in card  # Documentation section summary (single copy)
    assert "obsidian://open?path=" in card and "Approve all notes" not in card


def test_auto_approve_off_leaves_notes_pending(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    assert proj.auto_approve_generated_notes is False
    wi = _review_item(db_conn, settings, proj)
    _to_review_via_route(_client(settings), wi.id)
    assert len(_note_approvals(db_conn, wi.id, "PENDING")) == 2
    assert not (settings.vault_root / PROJECT_DIR / "Overview.md").exists()


def test_auto_approve_never_covers_agent_notes_or_human_curated_notes(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    ProjectService(db_conn, settings).update_project(proj.id, auto_approve_generated_notes=True)
    folder = settings.vault_root / PROJECT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "Overview.md").write_text("# My curated overview\n\nHand written.\n", encoding="utf-8")
    wi = _review_item(db_conn, settings, proj)
    approvals = ApprovalService(db_conn, vault_root=settings.vault_root)
    run_id = db_conn.execute(
        "INSERT INTO runs (project_id, work_item_id, workflow_type, execution_mode, status, adapter_name, created_at) "
        "VALUES (?, ?, 'ask', 'READ_ONLY', 'COMPLETED', 'noop', '2026-01-01T00:00:00Z')",
        (proj.id, wi.id),
    ).lastrowid
    summary = approvals.propose(
        project_id=proj.id,
        proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
        payload={"rel_path": f"{PROJECT_DIR}/Episodes/2026-01-01-wi-{wi.id}-x-summary.md", "content": "Agent summary"},
        work_item_id=wi.id,
        run_id=run_id,
    )
    DocumentationService(db_conn, settings).propose_for_work_item(wi.id)

    assert approvals.get_approval(summary.id).status == ApprovalStatus.PENDING  # agent-written: never auto
    overview = next(r for r in _note_approvals(db_conn, wi.id) if _rel(r).endswith("/Overview.md"))
    assert overview["status"] == "PENDING"  # human-curated file is not overwritten by the standing approval
    assert (folder / "Overview.md").read_text(encoding="utf-8").startswith("# My curated overview")
    episode = next(
        r for r in _note_approvals(db_conn, wi.id) if EPISODE_RE.match(_rel(r)) and r["run_id"] is None
    )
    assert episode["status"] == "APPROVED"


def test_pending_agent_proposal_for_same_path_is_not_overwritten(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    wi = _review_item(db_conn, settings, proj)
    run_id = db_conn.execute(
        "INSERT INTO runs (project_id, work_item_id, workflow_type, execution_mode, status, adapter_name, created_at) "
        "VALUES (?, ?, 'ask', 'READ_ONLY', 'COMPLETED', 'noop', '2026-01-01T00:00:00Z')",
        (proj.id, wi.id),
    ).lastrowid
    approvals = ApprovalService(db_conn, vault_root=settings.vault_root)
    agent = approvals.propose(
        project_id=proj.id,
        proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
        payload={"rel_path": f"{PROJECT_DIR}/Overview.md", "content": "agent overview"},
        run_id=run_id,
    )
    DocumentationService(db_conn, settings).propose_for_work_item(wi.id)
    assert json.loads(approvals.get_approval(agent.id).payload_json)["content"] == "agent overview"


# --- agent summary -----------------------------------------------------------------------------


def test_draft_summary_enqueues_read_only_run_and_is_guarded(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    wi = _review_item(db_conn, settings, proj)
    c = _client(settings)
    c.get("/")

    early = _post(c, f"/work-items/{wi.id}/draft-summary", json_=True)
    assert early.status_code in (400, 409, 422)  # still IN_PROGRESS

    _to_review_via_route(c, wi.id)
    resp = _post(c, f"/work-items/{wi.id}/draft-summary", json_=True)
    assert resp.status_code == 202
    row = db_conn.execute("SELECT * FROM runs WHERE id = ?", (resp.json()["run_id"],)).fetchone()
    assert row["execution_mode"] == "READ_ONLY" and row["status"] == "QUEUED"
    assert row["work_item_id"] == wi.id and row["adapter_name"] == "noop"
    assert "propose_obsidian_note" in row["prompt_text"]
    assert re.search(rf"{PROJECT_DIR}/Episodes/\d{{4}}-\d{{2}}-\d{{2}}-wi-{wi.id}-[a-z0-9-]+-summary\.md", row["prompt_text"])
    # no note proposal is created by the click itself
    assert not any(r["run_id"] for r in _note_approvals(db_conn, wi.id))
    # a second click while the run is queued is refused
    assert _post(c, f"/work-items/{wi.id}/draft-summary", json_=True).status_code == 409


# --- context packer ----------------------------------------------------------------------------


def _pack_notes(conn: sqlite3.Connection, settings: Settings, proj, wi_id: int | None = None):
    pack = ContextPacker(conn, settings).build_context_pack(proj.id, work_item_id=wi_id)
    return {Path(n["rel_path"]).name: n for n in pack["untrusted_obsidian_notes"]}, pack


def test_pack_uses_pending_content_flags_outdated_and_drops_superseded(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    folder = settings.vault_root / PROJECT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "Overview.md").write_text("# Docs — Project Overview\n\nSTALE vault content\n", encoding="utf-8")
    (folder / "Decisions.md").write_text("# Docs — Architectural Decisions\n\nold decisions\n", encoding="utf-8")
    (folder / "Findings.md").write_text(
        "---\nstatus: superseded\n---\n# Findings\n\nreplaced long ago\n", encoding="utf-8"
    )
    (folder / "Handoff.md").write_text("# Handoff\n\nfresh handoff\n", encoding="utf-8")

    notes, _ = _pack_notes(db_conn, settings, proj)
    assert "Findings.md" not in notes  # status: superseded
    assert notes["Overview.md"]["possibly_outdated"] is True
    assert notes["Decisions.md"]["possibly_outdated"] is True  # scanner produces no Decisions for this repo
    assert "possibly_outdated" not in notes["Handoff.md"]
    order = [Path(n["rel_path"]).name for n in _pack_notes(db_conn, settings, proj)[1]["untrusted_obsidian_notes"]]
    assert order.index("Handoff.md") < order.index("Overview.md")  # fresh notes first

    approvals = ApprovalService(db_conn, vault_root=settings.vault_root)
    upd = approvals.propose(
        project_id=proj.id,
        proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
        payload={
            "rel_path": f"{PROJECT_DIR}/Overview.md",
            "content": "# Docs — Project Overview\n\nNEW pending content\n",
            "expected_sha256": "",
        },
    )
    stub = approvals.propose(
        project_id=proj.id,
        proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
        payload={
            "rel_path": f"{PROJECT_DIR}/Decisions.md",
            "content": "# Docs — Decisions\n\nNo decisions detected by the latest scan (2026-11-11).\n",
        },
    )
    notes, _ = _pack_notes(db_conn, settings, proj)
    assert notes["Overview.md"]["superseded_by_pending_approval"] == upd.id
    assert "NEW pending content" in notes["Overview.md"]["content"]
    assert "STALE" not in notes["Overview.md"]["content"]
    assert "possibly_outdated" not in notes["Overview.md"]
    assert "Decisions.md" not in notes  # stub replacement pending -> excluded
    assert stub.id  # (kept for readability)


def test_pack_marks_scan_note_fresh_when_it_matches_the_working_tree(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    wi = _review_item(db_conn, settings, proj)
    svc = DocumentationService(db_conn, settings)
    svc.propose_for_work_item(wi.id)
    assert not svc.approve_all_notes(wi.id).failed
    notes, _ = _pack_notes(db_conn, settings, proj, wi.id)
    assert "possibly_outdated" not in notes["Overview.md"]

    # the code changes in the worktree -> the scan changes -> the vault note is flagged
    wt = Path(WorkItemService(db_conn).get_work_item(wi.id).worktree_path)  # type: ignore[arg-type]
    (wt / "pyproject.toml").write_text('[project]\nname = "x"\ndependencies = ["fastapi"]\n', encoding="utf-8")
    notes, _ = _pack_notes(db_conn, settings, proj, wi.id)
    assert notes["Overview.md"]["possibly_outdated"] is True


# --- settings plumbing -------------------------------------------------------------------------


def test_migration_adds_auto_approve_column_to_existing_database() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, slug TEXT NOT NULL UNIQUE,
            alias TEXT UNIQUE, repo_path TEXT NOT NULL, obsidian_path TEXT NOT NULL DEFAULT '',
            preferred_adapter TEXT NOT NULL DEFAULT 'noop', default_branch TEXT NOT NULL DEFAULT 'main',
            test_command TEXT NOT NULL DEFAULT '', is_focused INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"""
    )
    conn.execute(
        "INSERT INTO projects (name, slug, repo_path, created_at, updated_at) VALUES ('Old', 'old', '/x', 't', 't')"
    )
    init_db(conn)
    cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(projects)").fetchall()}
    assert "auto_approve_generated_notes" in cols
    assert conn.execute("SELECT auto_approve_generated_notes FROM projects").fetchone()[0] == 0
    init_db(conn)  # idempotent
    conn.close()


def test_cli_project_update_auto_approve_notes_flag(db_conn, settings, temp_git_repo) -> None:
    assert cli_main(["init"], settings=settings) == 0
    assert cli_main(["project", "add", "Cli Docs", "--repo", "$CODE_ROOT/alpha-app", "--alias", "cd"], settings=settings) == 0
    proj_svc = ProjectService(db_conn, settings)
    assert proj_svc.get_project("cd").auto_approve_generated_notes is False
    assert cli_main(["project", "update", "cd", "--auto-approve-notes", "on"], settings=settings) == 0
    assert proj_svc.get_project("cd").auto_approve_generated_notes is True
    assert cli_main(["project", "update", "cd", "--adapter", "noop"], settings=settings) == 0
    assert proj_svc.get_project("cd").auto_approve_generated_notes is True  # untouched by other updates
    assert cli_main(["project", "update", "cd", "--auto-approve-notes", "off"], settings=settings) == 0
    assert proj_svc.get_project("cd").auto_approve_generated_notes is False


def test_project_toggle_route_and_sidebar_label(db_conn, settings, temp_git_repo) -> None:
    proj = _register(db_conn, settings)
    c = _client(settings)
    html = c.get("/").text
    assert "Auto-write Tessella-generated notes (episodes &amp; scan refresh). Agent-written notes always need approval." in html
    resp = _post(c, f"/projects/{proj.id}/auto-approve-notes", {"enabled": "on", "return_to": "/"})
    assert resp.status_code == 303
    assert ProjectService(db_conn, settings).get_project(proj.id).auto_approve_generated_notes is True
    assert "checked" in c.get("/").text.split('data-setting="auto-approve-generated-notes"')[1][:200]
    _post(c, f"/projects/{proj.id}/auto-approve-notes", {"enabled": "off", "return_to": "/"})
    assert ProjectService(db_conn, settings).get_project(proj.id).auto_approve_generated_notes is False
