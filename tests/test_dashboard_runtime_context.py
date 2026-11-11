"""Dashboard sidebar context: real operator, MCP and adapter health (no demo placeholders)."""

from __future__ import annotations

import sqlite3

from app.api.deps import build_dashboard_context
from app.config import Settings


def test_dashboard_context_has_real_runtime_fields(db_conn: sqlite3.Connection, settings: Settings) -> None:
    ctx = build_dashboard_context(db_conn, settings)
    assert "operator_name" not in ctx
    names = [s["name"] for s in ctx["mcp_servers"]]
    assert names == ["tessella-obsidian", "tessella-companion"]
    assert all("ms" not in s["label"] for s in ctx["mcp_servers"])
    assert ctx["adapter_health"]["label"] in ("IDLE", "HEALTHY", "CLI MISSING")


def test_dashboard_context_has_metrics_and_spans_keys(db_conn: sqlite3.Connection, settings: Settings) -> None:
    ctx = build_dashboard_context(db_conn, settings)
    assert ctx["run_metrics"] == {}
    assert ctx["latest_run_spans"] == []
