"""Line-indexed diff comments: hunk numbering, POST coordinates, pinning, context pack."""

from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.models import PRReviewComment, WorkItemKind
from app.services import NotFoundError, ValidationError
from app.services.context_packer import ContextPacker
from app.services.pr_comments import PRCommentService, parse_diff_with_comments
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService

MULTI_HUNK = """diff --git a/a.py b/a.py
index 1..2 100644
--- a/a.py
+++ b/a.py
@@ -1,3 +1,3 @@
 one
-two
+TWO
 three
@@ -20,2 +20,3 @@ def f():
 twenty
+twenty-one
 twenty-two
diff --git a/new.py b/new.py
new file mode 100644
--- /dev/null
+++ b/new.py
@@ -0,0 +1,2 @@
+x = 1
+y = 2
"""


def _lines(parsed, ltype):
    return [(p["file_path"], p["old_line_no"], p["new_line_no"], p["text"]) for p in parsed if p["line_type"] == ltype]


def test_hunk_line_numbers_multi_hunk_and_new_file() -> None:
    parsed = parse_diff_with_comments(MULTI_HUNK)
    assert ("a.py", 2, None, "-two") in _lines(parsed, "del")
    adds = _lines(parsed, "add")
    assert ("a.py", None, 2, "+TWO") in adds
    assert ("a.py", None, 21, "+twenty-one") in adds
    assert ("new.py", None, 1, "+x = 1") in adds
    assert ("new.py", None, 2, "+y = 2") in adds
    ctx = _lines(parsed, "context")
    assert ("a.py", 3, 3, " three") in ctx
    assert ("a.py", 21, 22, " twenty-two") in ctx


def test_comment_pins_to_correct_side() -> None:
    def mk(i, line, side):
        return PRReviewComment(i, 1, "a.py", line, side, f"c{i}", "t", "t")

    parsed = parse_diff_with_comments(MULTI_HUNK, [mk(1, 2, "new"), mk(2, 2, "old")])
    new2 = [p for p in parsed if p["line_type"] == "add" and p["new_line_no"] == 2 and p["file_path"] == "a.py"][0]
    del2 = [p for p in parsed if p["line_type"] == "del" and p["old_line_no"] == 2][0]
    assert [c.id for c in new2["comments"]] == [1]
    assert [c.id for c in del2["comments"]] == [2]


@pytest.fixture
def wi_ctx(settings: Settings, db_conn, temp_git_repo):
    proj = ProjectService(db_conn, settings).register_project(
        name="Alpha", repo_path="$CODE_ROOT/alpha-app", preferred_adapter="noop", focus=True
    )
    wi = WorkItemService(db_conn).create_work_item(
        project_id=proj.id, title="W", description="d", kind=WorkItemKind.FEATURE
    )
    return proj, wi


def test_service_validation(db_conn, wi_ctx) -> None:
    _, wi = wi_ctx
    svc = PRCommentService(db_conn)
    for bad in ("../x.py", "a/../../x.py", "/etc/passwd", "C:/x.py"):
        with pytest.raises(ValidationError):
            svc.add_comment(wi.id, bad, 3, "hi")
    with pytest.raises(ValidationError):
        svc.add_comment(wi.id, "a.py", -4, "hi")
    with pytest.raises(NotFoundError):
        svc.add_comment(99999, "a.py", 3, "hi")


def test_context_pack_open_only_and_redacted(settings, db_conn, wi_ctx) -> None:
    proj, wi = wi_ctx
    svc = PRCommentService(db_conn)
    open_c = svc.add_comment(wi.id, "src.py", 7, "Rename this, token sk-ABCDEF0123456789ABCDEF0123456789")
    done = svc.add_comment(wi.id, "src.py", 9, "already fixed thing")
    svc.set_resolved(done.id)
    pack = ContextPacker(db_conn, settings).build_context_pack(proj.id, work_item_id=wi.id)
    entries = [e["entry"] for e in pack["untrusted_review_comments"]]
    assert len(entries) == 1 and entries[0].startswith("src.py:7")
    assert "ABCDEF0123456789ABCDEF0123456789" not in entries[0]
    assert "already fixed" not in str(pack)
    assert open_c.id


def test_post_comment_routes(settings: Settings, db_conn, wi_ctx) -> None:
    from app.main import create_app

    _, wi = wi_ctx
    client = TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")
    client.get("/")
    good = {"Origin": f"http://127.0.0.1:{settings.port}", "Accept": "application/json"}
    body = {"file_path": "src.py", "line_number": 4, "comment_text": "Hmm", "diff_side": "new"}

    r = client.post(f"/work-items/{wi.id}/comments", json=body, headers=good)
    assert r.status_code == 201
    assert (r.json()["file_path"], r.json()["line_number"]) == ("src.py", 4)

    assert client.post(
        f"/work-items/{wi.id}/comments", json=body, headers={**good, "Origin": "http://evil.example"}
    ).status_code in (400, 403)
    for bad in ({"line_number": -1}, {"line_number": "abc"}, {"file_path": "../../etc/passwd"}):
        r = client.post(f"/work-items/{wi.id}/comments", json={**body, **bad}, headers=good)
        assert r.status_code == 400 or r.status_code == 422, (bad, r.status_code)
    assert client.post("/work-items/99999/comments", json=body, headers=good).status_code == 404
    assert len(client.get(f"/work-items/{wi.id}/comments", headers=good).json()) == 1

    cid = r_id = client.get(f"/work-items/{wi.id}/comments", headers=good).json()[0]["id"]
    rr = client.post(f"/work-items/{wi.id}/comments/{cid}/resolve", headers=good)
    assert rr.status_code == 200 and rr.json()["resolved"] == 1
    assert r_id
