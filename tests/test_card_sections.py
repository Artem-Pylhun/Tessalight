"""Cockpit work item card: collapsible sections, no duplicated blocks, no legacy-panel swaps, tracked junk."""

from __future__ import annotations

from pathlib import Path
import re
import sqlite3
import subprocess
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
import pytest

import app.services.git_hygiene as hygiene
from app.config import Settings
from app.main import create_app
from app.models import ActorType, TaskStatus, WorkItemStatus
from app.services.projects import ProjectService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService

LONG_TITLE = (
    "Implement the very long first sentence of this step so that it clearly exceeds ninety characters "
    "in total length. Then a second sentence with more detail."
)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(cwd), shell=False, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _commit(cwd: Path, msg: str) -> None:
    _git(cwd, "-c", "user.name=Tester", "-c", "user.email=t@local", "commit", "-m", msg)


def _client(settings: Settings) -> TestClient:
    client = TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")
    assert client.get("/").status_code == 200
    return client


def _review_item(db_conn: sqlite3.Connection, settings: Settings):
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", default_branch="main", focus=True
    )
    wi_svc = WorkItemService(db_conn)
    wt_svc = WorktreeService(db_conn, settings)
    wi = wi_svc.create_work_item(project_id=proj.id, title="Sectioned card", kind="feature")
    tsvc = TaskService(db_conn)
    task = tsvc.create_task(project_id=proj.id, work_item_id=wi.id, title=LONG_TITLE)
    wi = wt_svc.ensure_worktree(wi.id)
    wt = Path(wi.worktree_path)  # type: ignore[arg-type]
    (wt / "feature.py").write_text("def feature():\n    return 1\n", encoding="utf-8")
    _git(wt, "add", "feature.py")
    _commit(wt, f"Task #{task.id}: {LONG_TITLE}")
    for st in (WorkItemStatus.READY, WorkItemStatus.IN_PROGRESS, WorkItemStatus.READY_FOR_REVIEW):
        wi_svc.transition_status_flexible(wi.id, st)
    return proj, wi, wt, wt_svc


def _card(html: str, wi_id: int) -> str:
    start = html.index(f'id="wi-card-{wi_id}"')
    return html[start : html.index("</article>", start)]


def test_expanded_card_sections_have_no_duplicates(db_conn, settings, temp_git_repo) -> None:
    _p, wi, _wt, _s = _review_item(db_conn, settings)
    card = _card(_client(settings).get("/").text, wi.id)
    for sec in ("changes", "tests", "agent", "danger"):
        assert f'data-sec="{sec}"' in card
    assert card.count('<details class="wf-sec') >= 4
    # one merge action row, one confirm-merged, one tests block
    assert card.count('data-action="merge-into-main"') == 1
    assert card.count('data-action="confirm-merge"') == 1
    assert card.count("data-testcmd-for=") <= 1
    assert card.count("Merge manually instead") == 1
    # legacy workflow block never appears inside a card
    for legacy in ("Work Items &amp; Worktrees", "Work Items & Worktrees", "IMPLEMENTATION WORKFLOW", "Propose Plan"):
        assert legacy not in card
    assert 'name="quick-add"' not in card and "work-items-panel" not in card
    # description only when present
    assert "No extra specification provided." not in card
    # compact commit list: short title, no full second sentence
    subjects = re.findall(r'class="commit-subject"[^>]*>(.*?)</span>', card)
    assert subjects and all("second sentence" not in s and len(s) <= 75 for s in subjects)


def test_long_step_titles_are_shortened_with_full_text_in_tooltip(db_conn, settings, temp_git_repo) -> None:
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", default_branch="main", focus=True
    )
    wi_svc = WorkItemService(db_conn)
    wi = wi_svc.create_work_item(project_id=proj.id, title="Steps", kind="feature")
    TaskService(db_conn).create_task(project_id=proj.id, work_item_id=wi.id, title=LONG_TITLE)
    wi_svc.transition_status_flexible(wi.id, "READY")
    wi_svc.transition_status_flexible(wi.id, "IN_PROGRESS")
    card = _card(_client(settings).get("/").text, wi.id)
    assert 'data-sec="steps"' in card
    assert f'title="{LONG_TITLE}"' in card
    assert '<span class="st-short">' in card
    short = re.search(r'<span class="st-short">(.*?)</span>', card).group(1)  # type: ignore[union-attr]
    assert len(short) <= 90 and "second sentence" not in short


def test_cockpit_card_forms_have_no_dangling_hx_targets(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, _s = _review_item(db_conn, settings)
    (wt / "__pycache__").mkdir()
    (wt / "__pycache__" / "x.pyc").write_bytes(b"\x00")
    _git(wt, "add", "-f", "__pycache__/x.pyc")
    _commit(wt, "pyc")
    html = _client(settings).get("/").text
    ids = set(re.findall(r'id="([^"]+)"', html))
    card = _card(html, wi.id)
    forms = re.findall(r"<form\b[^>]*>", card)
    assert len(forms) > 10
    for tag in forms:
        assert "hx-post" not in tag and "data-refresh-panels" not in tag, tag
    for target in re.findall(r'hx-target="#([^"]+)"', card):
        assert target in ids, f"hx-target #{target} is not in the page"
    assert "hx-target=\"#work-items-panel\"" not in card and "pr-drawer-body" not in card


def test_refused_htmx_file_action_never_swaps_legacy_panel(db_conn, settings, temp_git_repo) -> None:
    _p, wi, wt, _s = _review_item(db_conn, settings)
    (wt / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")  # makes remove refuse
    client = _client(settings)
    res = client.post(
        f"/work-items/{wi.id}/files/remove",
        data={"path": "feature.py", "return_to": f"/?view=workstation&wi={wi.id}"},
        headers={"Origin": f"http://127.0.0.1:{settings.port}", "HX-Request": "true"},
        follow_redirects=False,
    )
    assert res.status_code == 200
    assert "Work Items & Worktrees" not in res.text and "Work Items &amp; Worktrees" not in res.text
    loc = res.headers["HX-Redirect"]
    assert loc.startswith(f"/?view=workstation&wi={wi.id}&toast=")


def _post(client, settings, path, data):
    return client.post(
        path, data=data, headers={"Origin": f"http://127.0.0.1:{settings.port}"}, follow_redirects=False
    )


def test_pin_and_unpin_return_to_the_card(db_conn, settings, temp_git_repo) -> None:
    _p, wi, _wt, _s = _review_item(db_conn, settings)
    client = _client(settings)
    back = f"/?view=workstation&wi={wi.id}"
    res = _post(client, settings, f"/work-items/{wi.id}/pin-file", {"file_path": "src.py", "return_to": back})
    assert res.status_code == 303 and res.headers["location"] == back
    assert "src.py" in _card(client.get("/").text, wi.id)
    res = _post(client, settings, f"/work-items/{wi.id}/unpin-file", {"file_path": "src.py", "return_to": back})
    assert res.status_code == 303 and res.headers["location"] == back


# --------------------------------------------------------------- tracked junk on main


def _track_pyc_on_main(repo: Path) -> None:
    (repo / "__pycache__").mkdir(exist_ok=True)
    (repo / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"\x00main\x01")
    _git(repo, "add", "-f", "__pycache__/m.cpython-312.pyc")
    _commit(repo, "oops: pyc on main")


def _branch(db_conn, settings, temp_git_repo):
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", default_branch="main", focus=True
    )
    wi = WorkItemService(db_conn).create_work_item(project_id=proj.id, title="Junk", kind="feature")
    wi = WorktreeService(db_conn, settings).ensure_worktree(wi.id)
    return wi, Path(wi.worktree_path)  # type: ignore[arg-type]


def test_modified_tracked_junk_is_detected_and_untracked_on_branch(db_conn, settings, temp_git_repo) -> None:
    _track_pyc_on_main(temp_git_repo)
    wi, wt = _branch(db_conn, settings, temp_git_repo)
    pyc = wt / "__pycache__" / "m.cpython-312.pyc"
    pyc.write_bytes(b"\x00changed\x02")
    _git(wt, "add", "-f", "__pycache__/m.cpython-312.pyc")
    (wt / "__pycache__" / "added.cpython-312.pyc").write_bytes(b"\x00new")
    _git(wt, "add", "-f", "__pycache__/added.cpython-312.pyc")
    _commit(wt, "branch pyc changes")

    found = hygiene.find_committed_junk(wt, "main")
    assert found == ["__pycache__/added.cpython-312.pyc", "__pycache__/m.cpython-312.pyc"]
    wt_svc = WorktreeService(db_conn, settings)
    data = wt_svc.get_worktree_diff(wi.id)
    assert data["generated_files"] == found
    assert data["generated_on_main"] == ["__pycache__/m.cpython-312.pyc"]

    res = wt_svc.remove_generated_files(wi.id, actor=ActorType.HUMAN)
    assert res["removed"] == found
    assert pyc.exists()  # stays on disk
    assert _git(wt, "ls-files", "__pycache__") == ""
    assert hygiene.find_committed_junk(wt, "main") == []


def test_banner_counts_modified_junk_and_mentions_main(db_conn, settings, temp_git_repo) -> None:
    _track_pyc_on_main(temp_git_repo)
    wi, wt = _branch(db_conn, settings, temp_git_repo)
    (wt / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"\x00changed")
    _git(wt, "add", "-f", "__pycache__/m.cpython-312.pyc")
    (wt / "real.py").write_text("x = 1\n", encoding="utf-8")
    _git(wt, "add", "real.py")
    _commit(wt, "change")
    for st in (WorkItemStatus.READY, WorkItemStatus.IN_PROGRESS, WorkItemStatus.READY_FOR_REVIEW):
        WorkItemService(db_conn).transition_status_flexible(wi.id, st)
    card = _card(_client(settings).get("/").text, wi.id)
    assert "Remove generated files (1)" in card
    assert 'data-generated-on-main="1"' in card and ".gitignore" in card


@pytest.mark.parametrize("binary_added", [False, True])
def test_remove_binary_pyc_modified_or_added(db_conn, settings, temp_git_repo, binary_added) -> None:
    _track_pyc_on_main(temp_git_repo)
    wi, wt = _branch(db_conn, settings, temp_git_repo)
    rel = "__pycache__/new.cpython-312.pyc" if binary_added else "__pycache__/m.cpython-312.pyc"
    (wt / rel).write_bytes(b"\x00\xff\x01changed-binary")
    _git(wt, "add", "-f", rel)
    _commit(wt, "pyc")
    wt_svc = WorktreeService(db_conn, settings)
    status = {f["path"]: f["status"] for f in wt_svc.changed_files(wi.id)}[rel]
    assert status == ("A" if binary_added else "M")
    # advance to review so the review panel route is usable
    client = _client(settings)
    res = _post(client, settings, f"/work-items/{wi.id}/files/remove", {"path": rel, "return_to": "/?view=workstation"})
    assert res.status_code == 303
    assert parse_qs(urlparse(res.headers["location"]).query).get("toast")
    if binary_added:
        assert not (wt / rel).exists()
        assert rel not in _git(wt, "ls-files")
    else:
        assert (wt / rel).read_bytes() == b"\x00main\x01"  # main's version restored
        assert _git(wt, "log", "-1", "--format=%s").startswith("Restore")
    assert rel not in [f["path"] for f in wt_svc.changed_files(wi.id)]


def test_antigravity_uses_its_own_model_not_the_hermes_llm_model(settings: Settings) -> None:
    from dataclasses import replace

    from app.agents.factory import build_adapter

    s = replace(settings, llm_model="qwen2.5-coder:7b")
    assert s.agy_model == "Gemini 3.8 Flash (Medium)"
    adapter = build_adapter("antigravity", s, 1)
    assert adapter._model_name == "Gemini 3.8 Flash (Medium)"
    assert "qwen" not in adapter._model_name
