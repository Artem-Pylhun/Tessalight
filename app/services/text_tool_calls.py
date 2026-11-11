"""Deterministic fallback for local models that PRINT tool calls instead of executing them.

Only used inside an already human-started WORKSPACE_WRITE run, path-jailed to the isolated worktree.
Supports file creation / edit / append / delete only; everything else is reported and ignored. Never runs anything.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

# Adapters whose tools do not execute natively; the fallback is only on for these by default.
TEXT_TOOL_CALL_ADAPTERS: frozenset[str] = frozenset({"hermes"})

MAX_FILE_BYTES = 256 * 1024

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_START_RE = re.compile(r'\{\s*"(?:name|tool|function)"\s*:')

WRITE_TOOLS = {"write_file", "create_file"}
EDIT_TOOLS = {"edit_file", "str_replace", "replace_in_file"}
APPEND_TOOLS = {"append_file"}
DELETE_TOOLS = {"delete_file", "remove_file"}
_PATH_KEYS = ("path", "file_path", "filepath", "filename", "file")
_CONTENT_KEYS = ("content", "contents", "text", "file_text", "file_content")
_OLD_KEYS = ("old_str", "old_string", "old", "old_text", "search", "find")
_NEW_KEYS = ("new_str", "new_string", "new", "new_text", "replace", "replacement")
# Companion/MCP style calls are handled elsewhere; do not report them as unsupported.
_SILENT_PREFIXES = ("propose_", "ask_", "record_", "search_notes", "read_note")


def sanitize_model_json(raw_text: str) -> str:
    """Strip ANSI codes and repair invalid escapes in model-written JSON (same rules as the Hermes parser)."""
    text = _ANSI_RE.sub("", raw_text)
    text = re.sub(r"\\'", "'", text)
    return re.sub(r'\\(?![\\"/bfnrtu]|u[0-9a-fA-F]{4})', r"\\\\", text)


@dataclass(frozen=True, slots=True)
class ToolCallOutcome:
    tool: str
    path: str
    applied: bool
    reason: str = ""

    def message(self) -> str:
        if self.applied:
            return f"Applied text tool call {self.tool} {self.path}".rstrip()
        if self.reason.startswith("unsupported"):
            return f"Text tool call {self.tool} not applied (unsupported in text mode)"
        return f"Rejected text tool call {self.tool} {self.path}: {self.reason}".replace("  ", " ")


def extract_text_tool_calls(text: str) -> list[dict[str, Any]]:
    """Return tool-call dicts ({'name', 'arguments'}) printed in `text`, in order, duplicates removed."""
    clean = sanitize_model_json(text or "")
    decoder = json.JSONDecoder(strict=False)
    calls: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(obj: Any) -> None:
        if not isinstance(obj, dict):
            return
        fn = obj.get("function")
        if isinstance(fn, dict) and "name" in fn:
            obj = fn
        name = obj.get("name") or obj.get("tool")
        if not isinstance(name, str) or not name:
            return
        args = obj.get("arguments", obj.get("parameters"))
        if isinstance(args, str):
            try:
                args = json.loads(args, strict=False)
            except ValueError:
                args = None
        if not isinstance(args, dict):
            return
        key = json.dumps([name.strip().lower(), args], sort_keys=True, default=str)
        if key in seen:
            return
        seen.add(key)
        calls.append({"name": name.strip(), "arguments": args})

    pos = 0
    while True:
        m = _START_RE.search(clean, pos)
        if m is None:
            break
        try:
            obj, end = decoder.raw_decode(clean, m.start())
        except ValueError:
            pos = m.start() + 1
            continue
        add(obj)
        pos = end
    return calls


def _first(args: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in args and args[k] is not None:
            return args[k]
    return None


def _looks_binary(data: str) -> bool:
    if "\x00" in data:
        return True
    if not data:
        return False
    bad = sum(1 for ch in data if ord(ch) < 32 and ch not in "\n\r\t\f")
    return bad / len(data) > 0.02


def _eol(data: bytes) -> str:
    crlf = data.count(b"\r\n")
    lf = data.count(b"\n") - crlf
    return "\r\n" if crlf > lf else "\n"


def _atomic_write(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".tessella-tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class TextToolCallApplier:
    """Applies printed write/edit/append/delete tool calls to files inside one worktree."""

    def __init__(self, worktree: str | Path) -> None:
        self._base = Path(worktree).resolve()

    # -- path jail ---------------------------------------------------------------------------
    def resolve_path(self, raw: Any) -> tuple[Path | None, str]:
        if not isinstance(raw, str) or not raw.strip():
            return None, "missing path"
        rel = raw.strip().replace("\\", "/")
        if "\x00" in rel:
            return None, "invalid path"
        if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
            return None, "absolute paths are not allowed"
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if not parts:
            return None, "missing path"
        for part in parts:
            if part == "..":
                return None, "path escapes the worktree"
            if part.startswith("."):
                return None, "dotfiles and dot-directories are not allowed"
        candidate = self._base.joinpath(*parts)
        try:
            if candidate.is_symlink():
                return None, "symlink targets are not allowed"
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            return None, "unresolvable path"
        if not resolved.is_relative_to(self._base) or resolved == self._base:
            return None, "path escapes the worktree"
        if resolved.is_dir():
            return None, "path is a directory"
        return resolved, ""

    # -- application -------------------------------------------------------------------------
    def apply_text(self, text: str) -> list[ToolCallOutcome]:
        return [self.apply_call(c) for c in extract_text_tool_calls(text)]

    def apply_call(self, call: dict[str, Any]) -> ToolCallOutcome:
        name = str(call.get("name", ""))
        low = name.lower()
        args = call.get("arguments") or {}
        if low not in WRITE_TOOLS | EDIT_TOOLS | APPEND_TOOLS | DELETE_TOOLS:
            if low.startswith(_SILENT_PREFIXES):
                return ToolCallOutcome(name, "", False, "ignored")
            return ToolCallOutcome(name, "", False, "unsupported")
        raw_path = _first(args, _PATH_KEYS)
        shown = raw_path if isinstance(raw_path, str) else ""
        target, err = self.resolve_path(raw_path)
        if target is None:
            return ToolCallOutcome(name, shown, False, err)
        try:
            if low in DELETE_TOOLS:
                return self._delete(name, shown, target)
            if low in WRITE_TOOLS:
                return self._write(name, shown, target, args, append=False)
            if low in APPEND_TOOLS:
                return self._write(name, shown, target, args, append=True)
            return self._edit(name, shown, target, args)
        except OSError as exc:
            return ToolCallOutcome(name, shown, False, f"I/O error: {exc.__class__.__name__}")

    def _delete(self, name: str, shown: str, target: Path) -> ToolCallOutcome:
        """Delete one existing regular file inside the jail (the step commit makes it revertible)."""
        if not target.exists():
            return ToolCallOutcome(name, shown, False, "file does not exist")
        if not target.is_file():
            return ToolCallOutcome(name, shown, False, "not a regular file")
        target.unlink()
        return ToolCallOutcome(name, shown, True)

    def _check_content(self, content: Any) -> str:
        if not isinstance(content, str):
            return "missing content"
        if _looks_binary(content):
            return "binary-looking content"
        if len(content.encode("utf-8", errors="replace")) > MAX_FILE_BYTES:
            return "content exceeds 256 KB"
        return ""

    def _write(self, name: str, shown: str, target: Path, args: dict[str, Any], *, append: bool) -> ToolCallOutcome:
        content = _first(args, _CONTENT_KEYS)
        err = self._check_content(content)
        if err:
            return ToolCallOutcome(name, shown, False, err)
        existing = b""
        if target.exists():
            if target.stat().st_size > MAX_FILE_BYTES:
                return ToolCallOutcome(name, shown, False, "existing file exceeds 256 KB")
            existing = target.read_bytes()
            if b"\x00" in existing:
                return ToolCallOutcome(name, shown, False, "existing file looks binary")
        eol = _eol(existing) if existing else "\n"
        body = content.replace("\r\n", "\n")
        if eol == "\r\n":
            body = body.replace("\n", "\r\n")
        data = body.encode("utf-8")
        if append:
            data = existing + data
            if len(data) > MAX_FILE_BYTES:
                return ToolCallOutcome(name, shown, False, "result exceeds 256 KB")
        if data == existing and target.exists():
            return ToolCallOutcome(name, shown, False, "no change (identical content)")
        _atomic_write(target, data)
        return ToolCallOutcome(name, shown, True)

    def _edit(self, name: str, shown: str, target: Path, args: dict[str, Any]) -> ToolCallOutcome:
        old = _first(args, _OLD_KEYS)
        new = _first(args, _NEW_KEYS)
        if not isinstance(old, str) or not old or not isinstance(new, str):
            return ToolCallOutcome(name, shown, False, "missing old/new string")
        if not target.exists():
            return ToolCallOutcome(name, shown, False, "file does not exist")
        if target.stat().st_size > MAX_FILE_BYTES:
            return ToolCallOutcome(name, shown, False, "file exceeds 256 KB")
        raw = target.read_bytes()
        try:
            current = raw.decode("utf-8")
        except UnicodeDecodeError:
            return ToolCallOutcome(name, shown, False, "file is not UTF-8 text")
        if "\x00" in current:
            return ToolCallOutcome(name, shown, False, "file looks binary")
        err = self._check_content(new)
        if err:
            return ToolCallOutcome(name, shown, False, err)
        eol = _eol(raw)
        norm = current.replace("\r\n", "\n")
        old_n = old.replace("\r\n", "\n")
        new_n = new.replace("\r\n", "\n")
        count = norm.count(old_n)
        if count != 1:
            return ToolCallOutcome(
                name, shown, False, "old string not found" if count == 0 else f"old string matches {count} times"
            )
        if old_n == new_n:
            return ToolCallOutcome(name, shown, False, "no change (old equals new)")
        result = norm.replace(old_n, new_n, 1)
        if eol == "\r\n":
            result = result.replace("\n", "\r\n")
        data = result.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            return ToolCallOutcome(name, shown, False, "result exceeds 256 KB")
        _atomic_write(target, data)
        return ToolCallOutcome(name, shown, True)


def text_tool_calls_enabled(settings: Any, adapter_name: str | None) -> bool:
    """Opt-out switch (TESSELLA_APPLY_TEXT_TOOL_CALLS) combined with the per-adapter set."""
    if (adapter_name or "").lower() not in TEXT_TOOL_CALL_ADAPTERS:
        return False
    return bool(getattr(settings, "apply_text_tool_calls", True))
