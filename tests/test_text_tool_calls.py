"""TextToolCallApplier: printed tool calls from local models are applied safely inside the worktree."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

import app.services.text_tool_calls as ttc
from app.agents.base import AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.models import TaskStatus, WorkItemStatus
from app.services.step_chain import TEXT_MODE_RETRY_HINT, StepChainService
from app.services.tasks import TaskService
from app.services.text_tool_calls import (
    TextToolCallApplier,
    extract_text_tool_calls,
    text_tool_calls_enabled,
)
from app.services.work_items import WorkItemService
from tests.test_step_chain import (
    TOOL_TEXT,
    _client,
    _git_log,
    _post,
    _runs,
    _setup,
    _use_adapter,
    _wt,
)


def call(name: str, **args) -> str:
    return json.dumps({"name": name, "arguments": args})


@pytest.fixture
def wt(tmp_path: Path) -> Path:
    d = tmp_path / "wt"
    d.mkdir()
    return d


def test_fenced_and_bare_json_with_duplicates_and_multiple(wt: Path) -> None:
    text = (
        "Here:\n```json\n" + call("write_file", path="a.py", content="print('a')\n") + "\n```\n"
        + call("write_file", path="a.py", content="print('a')\n") + "\n"  # duplicate
        + "and bare: " + call("create_file", path="pkg/b.py", content="B = 1\n")
    )
    assert len(extract_text_tool_calls(text)) == 2
    outs = TextToolCallApplier(wt).apply_text(text)
    assert [o.applied for o in outs] == [True, True]
    assert (wt / "a.py").read_text() == "print('a')\n"
    assert (wt / "pkg" / "b.py").read_text() == "B = 1\n"
    assert outs[0].message() == "Applied text tool call write_file a.py"


def test_invalid_backslash_escapes_in_content_are_sanitised(wt: Path) -> None:
    raw = '{"name": "write_file", "arguments": {"path": "r.py", "content": "import re\\nre.compile(\'\\d+\')\\n"}}'
    outs = TextToolCallApplier(wt).apply_text(raw)
    assert outs[0].applied
    assert "\\d+" in (wt / "r.py").read_text()


def test_edit_file_requires_exact_single_match(wt: Path) -> None:
    (wt / "f.py").write_text("x = 1\ny = 2\nx = 1\n")
    ap = TextToolCallApplier(wt)
    dup = ap.apply_call({"name": "edit_file", "arguments": {"path": "f.py", "old_str": "x = 1", "new_str": "x = 9"}})
    assert not dup.applied and "2 times" in dup.reason
    miss = ap.apply_call({"name": "edit_file", "arguments": {"path": "f.py", "old_str": "zzz", "new_str": "q"}})
    assert not miss.applied and "not found" in miss.reason
    ok = ap.apply_call(
        {"name": "str_replace", "arguments": {"path": "f.py", "old_string": "y = 2", "new_string": "y = 3"}}
    )
    assert ok.applied
    ok2 = ap.apply_call(
        {"name": "replace_in_file", "arguments": {"path": "f.py", "search": "y = 3", "replace": "y = 4"}}
    )
    assert ok2.applied
    assert (wt / "f.py").read_text() == "x = 1\ny = 4\nx = 1\n"


def test_append_file_and_crlf_preserved(wt: Path) -> None:
    (wt / "c.txt").write_bytes(b"one\r\ntwo\r\n")
    ap = TextToolCallApplier(wt)
    assert ap.apply_call({"name": "append_file", "arguments": {"path": "c.txt", "content": "three\n"}}).applied
    assert (wt / "c.txt").read_bytes() == b"one\r\ntwo\r\nthree\r\n"
    assert ap.apply_call(
        {"name": "edit_file", "arguments": {"path": "c.txt", "old_str": "two\n", "new_str": "2\n"}}
    ).applied
    assert (wt / "c.txt").read_bytes() == b"one\r\n2\r\nthree\r\n"


@pytest.mark.parametrize(
    "path",
    [
        "../escape.txt",
        "a/../../escape.txt",
        "/etc/passwd",
        "C:\\Windows\\x.txt",
        ".git/config",
        ".env",
        ".github/w.yml",
        "sub/.hidden",
    ],
)
def test_unsafe_paths_rejected(wt: Path, tmp_path: Path, path: str) -> None:
    (wt / ".git").mkdir()
    out = TextToolCallApplier(wt).apply_call({"name": "write_file", "arguments": {"path": path, "content": "x"}})
    assert not out.applied
    assert not (tmp_path / "escape.txt").exists()
    assert not (wt / ".env").exists() and not (wt / ".git" / "config").exists()


def test_symlink_escape_rejected(wt: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (wt / "link").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    out = TextToolCallApplier(wt).apply_call(
        {"name": "write_file", "arguments": {"path": "link/x.txt", "content": "x"}}
    )
    assert not out.applied and not (outside / "x.txt").exists()


def test_unsupported_tools_ignored_and_reported(wt: Path) -> None:
    text = (
        call("run_command", command="rm -rf /")
        + call("delete_file", path="a")
        + call("write_file", path="ok.txt", content="1")
    )
    outs = TextToolCallApplier(wt).apply_text(text)
    assert [o.applied for o in outs] == [False, False, True]
    assert "not applied (unsupported in text mode)" in outs[0].message()
    assert (wt / "ok.txt").exists()


def test_oversize_and_binary_rejected(wt: Path) -> None:
    ap = TextToolCallApplier(wt)
    big = ap.apply_call({"name": "write_file", "arguments": {"path": "big.txt", "content": "a" * (256 * 1024 + 1)}})
    assert not big.applied and "256 KB" in big.reason
    binary = ap.apply_call({"name": "write_file", "arguments": {"path": "b.bin", "content": "a\x00b"}})
    assert not binary.applied
    assert not (wt / "big.txt").exists() and not (wt / "b.bin").exists()


def test_atomic_write_leaves_no_temp_files_and_survives_failure(wt: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (wt / "k.txt").write_text("old\n")
    ap = TextToolCallApplier(wt)
    assert ap.apply_call({"name": "write_file", "arguments": {"path": "k.txt", "content": "new\n"}}).applied
    assert [p.name for p in wt.iterdir()] == ["k.txt"]

    def boom(src, dst):
        raise OSError("disk")

    monkeypatch.setattr(ttc.os, "replace", boom)
    out = ap.apply_call({"name": "write_file", "arguments": {"path": "k.txt", "content": "newer\n"}})
    assert not out.applied
    assert (wt / "k.txt").read_text() == "new\n"
    assert [p.name for p in wt.iterdir()] == ["k.txt"]  # temp file cleaned up


def test_enabled_per_adapter_and_flag(settings) -> None:
    assert text_tool_calls_enabled(settings, "hermes")
    assert not text_tool_calls_enabled(settings, "claude_code")
    assert not text_tool_calls_enabled(replace(settings, apply_text_tool_calls=False), "hermes")


def test_settings_env_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from app.config import Settings

    monkeypatch.setenv("TESSELLA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TESSELLA_APPLY_TEXT_TOOL_CALLS", "0")
    assert Settings.from_env().apply_text_tool_calls is False
    monkeypatch.delenv("TESSELLA_APPLY_TEXT_TOOL_CALLS")
    assert Settings.from_env().apply_text_tool_calls is True


# -- through the step chain ---------------------------------------------------------------------
class TextOnlyAdapter(CodingAgentAdapter):
    def __init__(self, text: str) -> None:
        self._text = text

    @property
    def name(self) -> str:
        return "noop"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        return AgentRunResult(summary_text=self._text, assistant_messages=[self._text], model_name="fake")


def _enable_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ttc, "TEXT_TOOL_CALL_ADAPTERS", frozenset({"hermes", "noop"}))


def test_applied_text_call_commits_and_completes_step_chain(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _enable_noop(monkeypatch)
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha"])
    text = (
        "```json\n" + call("write_file", path="todo.py", content="TODO = []\n") + "\n```\n"
        + call("run_command", cmd="ls")
    )
    _use_adapter(monkeypatch, TextOnlyAdapter(text))
    c = _client(settings)
    c.get("/")
    resp = _post(c, f"/work-items/{wi.id}/implement-plan", json=True)
    assert resp.status_code == 201
    assert resp.json()["status"] == "COMPLETED"
    wt = _wt(db_conn, wi.id)
    assert (wt / "todo.py").read_text() == "TODO = []\n"
    assert f"Task #{tasks[0].id}: Alpha" in _git_log(str(wt))
    assert TaskService(db_conn).get_task(tasks[0].id).status == TaskStatus.DONE
    assert WorkItemService(db_conn).get_work_item(wi.id).status == WorkItemStatus.READY_FOR_REVIEW
    run = _runs(db_conn, wi.id)[0]
    assert "todo.py" in run["summary_text"]
    traces = [
        json.loads(r["payload_json"])["text"]
        for r in db_conn.execute(
            "SELECT payload_json FROM trace_events WHERE run_id = ? AND event_type = 'tool_result' ORDER BY seq",
            (run["id"],),
        )
    ]
    assert "[TOOL_RESULT] Applied text tool call write_file todo.py" in traces[0]
    assert "not applied (unsupported in text mode)" in traces[1]


def test_nothing_applicable_keeps_failed_message(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _enable_noop(monkeypatch)
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha"])
    _use_adapter(monkeypatch, TextOnlyAdapter(TOOL_TEXT.replace("a.txt", ".env")))
    c = _client(settings)
    c.get("/")
    resp = _post(c, f"/work-items/{wi.id}/implement-plan", json=True)
    msg = resp.json()["error_message"]
    assert resp.json()["status"] == "FAILED"
    assert msg.startswith("Agent made no changes for step 1.") and "printed tool calls as text" in msg
    assert TaskService(db_conn).get_task(tasks[0].id).status == TaskStatus.OPEN


def test_flag_off_not_applied(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    _enable_noop(monkeypatch)
    off = replace(settings, apply_text_tool_calls=False)
    _, wi, tasks = _setup(db_conn, off, temp_git_repo, ["Alpha"])
    _use_adapter(monkeypatch, TextOnlyAdapter(call("write_file", path="todo.py", content="x\n")))
    c = _client(off)
    c.get("/")
    resp = _post(c, f"/work-items/{wi.id}/implement-plan", json=True)
    assert resp.json()["status"] == "FAILED"
    assert not (_wt(db_conn, wi.id) / "todo.py").exists()


def test_adapter_not_in_set_is_unaffected(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    # "noop" is not in the default set (stands in for claude_code, which executes tools natively).
    _, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha"])
    _use_adapter(monkeypatch, TextOnlyAdapter(call("write_file", path="todo.py", content="x\n")))
    c = _client(settings)
    c.get("/")
    resp = _post(c, f"/work-items/{wi.id}/implement-plan", json=True)
    assert resp.json()["status"] == "FAILED"
    assert not (_wt(db_conn, wi.id) / "todo.py").exists()


def test_retry_prompt_for_hermes_after_text_mode_failure(db_conn, settings, temp_git_repo, monkeypatch) -> None:
    from app.services.runs import RunService

    proj, wi, tasks = _setup(db_conn, settings, temp_git_repo, ["Alpha"])
    db_conn.execute("UPDATE projects SET preferred_adapter = 'hermes' WHERE id = ?", (proj.id,))
    db_conn.commit()
    svc = StepChainService(db_conn, settings)
    runs = RunService(db_conn, settings=settings)
    first = svc.enqueue_task_run(runs, wi.id, tasks[0].id, chain=False, start_immediately=False)
    assert TEXT_MODE_RETRY_HINT not in first.prompt_text
    db_conn.execute(
        "UPDATE runs SET status = 'FAILED', error_message = ? WHERE id = ?",
        ("Agent made no changes for step 1. It printed tool calls as text instead", first.id),
    )
    db_conn.commit()
    second = svc.enqueue_task_run(runs, wi.id, tasks[0].id, chain=False, start_immediately=False)
    assert TEXT_MODE_RETRY_HINT in second.prompt_text
    assert "COMPLETE new file content" in second.prompt_text
