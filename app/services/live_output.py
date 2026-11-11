"""In-memory live output hub: per-run token/stdout buffer with replay for late SSE subscribers.

Adapters push raw output chunks while a run executes. Each chunk is secret-redacted, appended
to a bounded per-run buffer, and broadcast to SSE listeners. A viewer that connects mid-run first
receives the buffered text (replay), then follows new chunks without gaps or duplicates.

Nothing here is durable: the SQLite trace log remains the system of record. The hub only keeps
the most recent runs so memory stays bounded.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
import threading
from typing import Any

from app.security import redact_secrets

MAX_BUFFER_CHARS = 256_000
MAX_TRACKED_RUNS = 32

LiveListener = Callable[[dict[str, Any]], None]


@dataclass
class _RunBuffer:
    chunks: list[str] = field(default_factory=list)
    length: int = 0
    dropped_chars: int = 0
    finished: bool = False


class LiveOutputHub:
    """Thread-safe store of live adapter output with offset-based replay."""

    def __init__(self, *, max_chars: int = MAX_BUFFER_CHARS, max_runs: int = MAX_TRACKED_RUNS) -> None:
        self._lock = threading.Lock()
        self._runs: OrderedDict[int, _RunBuffer] = OrderedDict()
        self._max_chars = max_chars
        self._max_runs = max_runs
        self._listeners: list[LiveListener] = []

    def add_listener(self, listener: LiveListener) -> None:
        with self._lock:
            self._listeners.append(listener)

    def _buffer(self, run_id: int) -> _RunBuffer:
        buf = self._runs.get(run_id)
        if buf is None:
            buf = _RunBuffer()
            self._runs[run_id] = buf
            while len(self._runs) > self._max_runs:
                self._runs.popitem(last=False)
        else:
            self._runs.move_to_end(run_id)
        return buf

    def emit(self, run_id: int, text: str, *, kind: str = "text") -> dict[str, Any] | None:
        """Append a redacted chunk and notify listeners. Returns the broadcast event."""
        if not text:
            return None
        safe_text, redacted = redact_secrets(text)
        with self._lock:
            buf = self._buffer(run_id)
            offset = buf.length
            buf.chunks.append(safe_text)
            buf.length += len(safe_text)
            # Trim oldest chunks when over budget; offsets stay absolute.
            kept = buf.length - buf.dropped_chars
            while kept > self._max_chars and len(buf.chunks) > 1:
                removed = buf.chunks.pop(0)
                buf.dropped_chars += len(removed)
                kept -= len(removed)
            listeners = list(self._listeners)
        event = {
            "type": "live",
            "run_id": run_id,
            "offset": offset,
            "text": safe_text,
            "kind": kind,
            "redacted": bool(redacted),
        }
        for listener in listeners:
            try:
                listener(event)
            except Exception:
                pass
        return event

    def snapshot(self, run_id: int) -> tuple[str, int]:
        """Return (buffered_text, end_offset). end_offset is the absolute length emitted so far."""
        with self._lock:
            buf = self._runs.get(run_id)
            if buf is None:
                return "", 0
            return "".join(buf.chunks), buf.length

    def mark_finished(self, run_id: int) -> None:
        with self._lock:
            buf = self._runs.get(run_id)
            if buf is not None:
                buf.finished = True

    def discard(self, run_id: int) -> None:
        """Forget the buffered output of a run (used when its work item is deleted)."""
        with self._lock:
            self._runs.pop(run_id, None)

    def sink_for(self, run_id: int | None) -> Callable[[str], None] | None:
        """Return a callable adapters can use to push raw text chunks for one run."""
        if run_id is None:
            return None

        def _sink(text: str, kind: str = "text") -> None:
            self.emit(run_id, text, kind=kind)

        return _sink


GLOBAL_LIVE_OUTPUT = LiveOutputHub()


def _forward_to_run_broadcaster(event: dict[str, Any]) -> None:
    from app.services.runs import GLOBAL_RUN_BROADCASTER

    GLOBAL_RUN_BROADCASTER.broadcast(int(event["run_id"]), event)


GLOBAL_LIVE_OUTPUT.add_listener(_forward_to_run_broadcaster)
