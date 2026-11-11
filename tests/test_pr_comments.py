"""Unit and integration tests for inline PR diff commenting and 1-click fix dispatch."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import sqlite3
import subprocess

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.db import connect_db, init_db
from app.main import create_app
from app.models import ActorType, WorkItemKind, WorkItemStatus
from app.services import NotFoundError, ValidationError
from app.services.pr_comments import PRCommentService, parse_diff_with_comments
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


def test_pr_comments_service_crud_and_formatting(tmp_path: Path) -> None:
    db_file = tmp_path / "test.db"
    conn = connect_db(db_file)
    init_db(conn)

    # Insert test project and work item to satisfy foreign keys
    now = "2026-10-27T00:00:00"
    conn.execute(
        "INSERT INTO projects (id, name, slug, repo_path, created_at, updated_at) VALUES (1, 'P', 'p', 'F:/Code', ?, ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO work_items (id, project_id, title, slug, created_at, updated_at) VALUES (1, 1, 'W', 'w', ?, ?)",
        (now, now),
    )

    svc = PRCommentService(conn)

    # 1. Validation errors
    with pytest.raises(ValidationError, match="File path"):
        svc.add_comment(work_item_id=1, file_path="", line_number=10, comment_text="Test")

    with pytest.raises(ValidationError, match="Line number"):
        svc.add_comment(work_item_id=1, file_path="a.py", line_number=-1, comment_text="Test")

    with pytest.raises(ValidationError, match="Comment text"):
        svc.add_comment(work_item_id=1, file_path="a.py", line_number=10, comment_text="   ")

    # 2. Add comments
    c1 = svc.add_comment(
        work_item_id=1,
        file_path="src/utils.py",
        line_number=42,
        comment_text="Refactor this method to use async/await",
        diff_side="new",
    )
    assert c1.id > 0
    assert c1.work_item_id == 1
    assert c1.file_path == "src/utils.py"
    assert c1.line_number == 42
    assert c1.comment_text == "Refactor this method to use async/await"

    c2 = svc.add_comment(
        work_item_id=1,
        file_path="src/main.py",
        line_number=15,
        comment_text="Missing null check here",
        diff_side="add",
    )
    assert c2.id > c1.id

    # 3. List comments
    comments = svc.list_comments(1)
    assert len(comments) == 2
    assert comments[0].file_path == "src/main.py"
    assert comments[1].file_path == "src/utils.py"

    # 4. Update comment
    updated = svc.update_comment(c1.id, "Refactor this method using asyncio.gather")
    assert updated.comment_text == "Refactor this method using asyncio.gather"

    # 5. Format prompt for 1-click fix dispatch
    prompt = svc.format_review_comments_prompt(1)
    assert "2 inline PR review feedback item(s)" in prompt
    assert "src/main.py, Line: 15 -> Missing null check here" in prompt
    assert "src/utils.py, Line: 42 -> Refactor this method using asyncio.gather" in prompt

    # 6. Delete comment
    svc.delete_comment(c1.id)
    assert len(svc.list_comments(1)) == 1

    # 7. Clear comments
    cleared = svc.clear_comments(1)
    assert cleared == 1
    assert len(svc.list_comments(1)) == 0


def test_parse_diff_with_comments_attachment() -> None:
    raw_diff = """diff --git a/app/calc.py b/app/calc.py
index 1111..2222 100644
--- a/app/calc.py
+++ b/app/calc.py
@@ -10,3 +10,4 @@
 def add(a, b):
-    return a-b
+    # Fixed addition
+    return a+b
"""
    # Create fake comments
    from app.models import PRReviewComment
    c1 = PRReviewComment(
        id=1,
        work_item_id=9,
        file_path="app/calc.py",
        line_number=11,
        diff_side="new",
        comment_text="Check for integer overflow",
        created_at="2026-10-27T00:00:00",
        updated_at="2026-10-27T00:00:00",
    )

    parsed = parse_diff_with_comments(raw_diff, [c1])
    assert len(parsed) > 0

    # Line 11 should have comment c1 attached
    matching = [p for p in parsed if p.get("new_line_no") == 11 and p.get("file_path") == "app/calc.py"]
    assert len(matching) > 0
    assert len(matching[0]["comments"]) == 1
    assert matching[0]["comments"][0].comment_text == "Check for integer overflow"


def test_pr_comments_api_and_dispatch(
    settings: Settings,
    temp_git_repo: Path,
    tmp_path: Path,
) -> None:
    print("STEP 0: create app")
    app = create_app(settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")
    client.get("/")
    headers = {
        "Origin": f"http://127.0.0.1:{settings.port}",
        "Accept": "application/json",
    }

    print("STEP 1: register project")
    p_resp = client.post(
        "/projects",
        json={"name": "PR Review Project", "repo_path": "$CODE_ROOT/alpha-app", "preferred_adapter": "noop", "focus": True},
        headers=headers,
    )
    proj_id = p_resp.json()["id"]

    print("STEP 2: create work item")
    wi_resp = client.post(
        "/work-items",
        json={"project_id": proj_id, "title": "Inline Comments Test", "kind": "feature"},
        headers=headers,
    )
    wi_id = wi_resp.json()["id"]

    print("STEP 3: create worktree")
    wt_resp = client.post(f"/work-items/{wi_id}/worktree", headers=headers)
    assert wt_resp.status_code in (200, 201)
    wt_info = wt_resp.json()
    wt_dir = Path(wt_info["worktree_path"])
    (wt_dir / "src.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n# updated\n", encoding="utf-8")

    print("STEP 4: add comment")
    c1_resp = client.post(
        f"/work-items/{wi_id}/comments",
        json={
            "file_path": "src.py",
            "line_number": 2,
            "comment_text": "Add type annotations here",
            "diff_side": "new",
        },
        headers=headers,
    )
    assert c1_resp.status_code == 201
    c1_id = c1_resp.json()["id"]
    assert c1_resp.json()["comment_text"] == "Add type annotations here"

    print("STEP 5: list comments")
    list_resp = client.get(f"/work-items/{wi_id}/comments", headers=headers)
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1

    print("STEP 6: review diff")
    htmx_headers = {
        "Origin": f"http://127.0.0.1:{settings.port}",
        "HX-Request": "true",
    }
    diff_resp = client.get(f"/work-items/{wi_id}/review-diff", headers=htmx_headers)
    assert diff_resp.status_code == 200
    assert "Add type annotations here" in diff_resp.text
    assert "Dispatch Review Comments to Agent" in diff_resp.text

    print("STEP 7: dispatch comments")
    disp_resp = client.post(f"/work-items/{wi_id}/dispatch-comments", headers=headers)
    print("STEP 8: dispatch done")
    assert disp_resp.status_code == 201
    disp_data = disp_resp.json()
    assert disp_data["dispatched_comments_count"] == 1
    assert "Add type annotations here" in disp_data["prompt_text"]

    print("STEP 9: list after")
    list_after = client.get(f"/work-items/{wi_id}/comments", headers=headers)
    assert len(list_after.json()) == 0

