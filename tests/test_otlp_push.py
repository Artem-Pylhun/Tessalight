"""Optional loopback-only OTLP/JSON push."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
from pathlib import Path
import threading

from app.db import connect_db, init_db
from app.services.telemetry import (
    post_otlp_payload,
    push_run_trace_async,
    validate_otlp_endpoint,
)


def _conn(tmp_path: Path):
    db = tmp_path / "t.db"
    init_db(db)
    return connect_db(db)


def test_disabled_by_default(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("TESSELLA_OTLP_ENDPOINT", raising=False)
    conn = _conn(tmp_path)
    assert push_run_trace_async(conn, 1) is None
    conn.close()


def test_non_loopback_rejected(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        assert validate_otlp_endpoint("http://example.com:4318/v1/traces") is None
        assert validate_otlp_endpoint("http://10.0.0.5:4318/v1/traces") is None
        assert validate_otlp_endpoint("file:///etc/passwd") is None
    assert "rejected" in caplog.text
    for ok in ("http://127.0.0.1:4318/v1/traces", "http://localhost:4318/x", "http://[::1]:4318/x"):
        assert validate_otlp_endpoint(ok) == ok


def test_payload_posted_to_local_server(tmp_path: Path) -> None:
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append(json.loads(body))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        conn = _conn(tmp_path)
        endpoint = f"http://127.0.0.1:{server.server_port}/v1/traces"
        thread = push_run_trace_async(conn, 1, endpoint=endpoint)
        assert thread is not None
        thread.join(timeout=5)
        conn.close()
    finally:
        server.shutdown()
        server.server_close()
    assert len(received) == 1
    assert "resourceSpans" in received[0]


def test_failure_does_not_raise() -> None:
    assert post_otlp_payload("http://127.0.0.1:1/v1/traces", {"a": 1}, timeout=1) is False
