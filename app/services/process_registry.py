"""Thread-safe active subprocess registry for deterministic run cancellation and timeouts."""

from __future__ import annotations

import subprocess
import threading


class ProcessRegistry:
    """Registry mapping active run_id -> subprocess.Popen for real cancellation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: dict[int, subprocess.Popen[str]] = {}

    def register(self, run_id: int, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            self._procs[run_id] = proc

    def unregister(self, run_id: int) -> None:
        with self._lock:
            self._procs.pop(run_id, None)

    def get(self, run_id: int) -> subprocess.Popen[str] | None:
        with self._lock:
            return self._procs.get(run_id)

    def terminate(self, run_id: int, grace_seconds: float = 2.0) -> bool:
        with self._lock:
            proc = self._procs.get(run_id)
        if proc is None:
            return False
        if proc.poll() is not None:
            self.unregister(run_id)
            return False
        try:
            proc.terminate()
            try:
                proc.wait(timeout=grace_seconds)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
            return True
        except OSError:
            return False
        finally:
            self.unregister(run_id)


GLOBAL_PROCESS_REGISTRY = ProcessRegistry()
