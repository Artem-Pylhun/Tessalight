"""OpenTelemetry-aligned hierarchical span recorder, GenAI cost estimator, and OTLP JSON exporter."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
import ipaddress
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from typing import Any
from urllib import request as urlrequest
from urllib.parse import urlparse

from app.db import immediate_transaction
from app.models import Span, utc_now_iso
from app.security import sanitize_payload

logger = logging.getLogger(__name__)

OTLP_ENDPOINT_ENV = "TESSELLA_OTLP_ENDPOINT"
OTLP_TIMEOUT_SECONDS = 3.0


# Per-1M-token USD pricing table (local Ollama / Hermes / Noop are $0.00)
_MODEL_PRICING_PER_1M_USD: dict[str, tuple[float, float]] = {
    "claude-3-5-sonnet": (3.00, 15.00),
    "claude-3-7-sonnet": (3.00, 15.00),
    "claude-sonnet-4": (3.00, 15.00),
    "claude-3-5-haiku": (0.80, 4.00),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.5-flash": (0.15, 0.60),
}


def estimate_cost_usd(
    adapter_name: str,
    model_name: str,
    prompt_tokens: int | None,
    completion_tokens: int | None,
) -> float:
    """Estimate USD cost for a run; local adapters (hermes/ollama/noop) are always $0.0."""
    clean_adapter = (adapter_name or "").strip().lower()
    if clean_adapter in ("noop", "hermes", "ollama", "local"):
        return 0.0
    p_tok = max(0, int(prompt_tokens or 0))
    c_tok = max(0, int(completion_tokens or 0))
    if p_tok == 0 and c_tok == 0:
        return 0.0
    clean_model = (model_name or "").strip().lower()
    for prefix, (in_rate, out_rate) in _MODEL_PRICING_PER_1M_USD.items():
        if prefix in clean_model:
            return round((p_tok * in_rate + c_tok * out_rate) / 1_000_000.0, 6)
    if clean_adapter in ("claude", "claude_code"):
        return round((p_tok * 3.00 + c_tok * 15.00) / 1_000_000.0, 6)
    return 0.0


def validate_otlp_endpoint(endpoint: str | None) -> str | None:
    """Return the endpoint if it is an http(s) URL on a loopback host, else None (with a warning)."""
    raw = (endpoint or "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
    except ValueError:
        logger.warning("OTLP endpoint %r is not a valid URL; push disabled.", raw)
        return None
    loopback = host == "localhost"
    if not loopback and host:
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
    if parsed.scheme not in ("http", "https") or not loopback:
        logger.warning("OTLP endpoint %r rejected: only loopback http(s) hosts are allowed.", raw)
        return None
    return raw


def post_otlp_payload(endpoint: str, payload: dict[str, Any], timeout: float = OTLP_TIMEOUT_SECONDS) -> bool:
    """POST an OTLP/JSON payload. Never raises; returns True on 2xx."""
    try:
        body = json.dumps(payload).encode("utf-8")
        req = urlrequest.Request(
            endpoint, data=body, method="POST", headers={"Content-Type": "application/json"}
        )
        with urlrequest.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - loopback validated
            return 200 <= int(resp.status) < 300
    except Exception as exc:
        logger.warning("OTLP push to %s failed: %s", endpoint, exc)
        return False


def push_run_trace_async(
    conn: sqlite3.Connection, run_id: int, endpoint: str | None = None
) -> threading.Thread | None:
    """Build the run's OTLP JSON now and POST it from a daemon thread. Off unless an endpoint is set."""
    try:
        chosen = validate_otlp_endpoint(
            endpoint if endpoint is not None else os.environ.get(OTLP_ENDPOINT_ENV)
        )
        if chosen is None:
            return None
        payload = TelemetryService(conn).export_otlp_json(run_id)
        thread = threading.Thread(
            target=post_otlp_payload, args=(chosen, payload), name=f"otlp-push-{run_id}", daemon=True
        )
        thread.start()
        return thread
    except Exception as exc:
        logger.warning("OTLP push setup failed for run %s: %s", run_id, exc)
        return None


class TelemetryService:
    """Record hierarchical spans and compute latency/token/cost observability metrics."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @staticmethod
    def trace_id_for_run(project_id: int, work_item_id: int | None, run_id: int) -> str:
        seed = f"tessella-p{project_id}-wi{work_item_id or 0}-r{run_id}"
        return seed.encode("utf-8").hex().ljust(32, "0")[:32]

    @contextmanager
    def start_span(
        self,
        *,
        run_id: int,
        trace_id: str,
        name: str,
        parent_span_id: str | None = None,
        work_item_id: int | None = None,
        kind: str = "INTERNAL",
        attributes: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        span_id = secrets.token_hex(8)
        start_ns = time.time_ns()
        attrs: dict[str, Any] = dict(attributes or {})
        status_code = "OK"
        span_ctx = {"span_id": span_id, "trace_id": trace_id, "attributes": attrs}
        try:
            yield span_ctx
        except Exception as exc:
            status_code = "ERROR"
            attrs["exception.type"] = type(exc).__name__
            attrs["exception.message"] = str(exc)
            raise
        finally:
            end_ns = time.time_ns()
            duration_ms = max(0, (end_ns - start_ns) // 1_000_000)
            safe_attrs_json, _, _ = sanitize_payload(attrs)
            try:
                with immediate_transaction(self._conn):
                    self._conn.execute(
                        """
                        INSERT INTO spans (
                            trace_id, span_id, parent_span_id, run_id, work_item_id,
                            name, kind, status_code, start_time_unix_nano,
                            end_time_unix_nano, duration_ms, attributes_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            trace_id,
                            span_id,
                            parent_span_id,
                            run_id,
                            work_item_id,
                            name,
                            kind if kind in ("INTERNAL", "CLIENT", "SERVER") else "INTERNAL",
                            status_code,
                            start_ns,
                            end_ns,
                            duration_ms,
                            safe_attrs_json,
                            utc_now_iso(),
                        ),
                    )
            except Exception:
                pass

    def list_spans_for_run(self, run_id: int) -> list[Span]:
        rows = self._conn.execute(
            "SELECT * FROM spans WHERE run_id = ? ORDER BY start_time_unix_nano ASC, id ASC",
            (run_id,),
        ).fetchall()
        return [Span.from_row(r) for r in rows]

    def export_otlp_json(self, run_id: int) -> dict[str, Any]:
        """Export a run's span tree in OpenTelemetry OTLP/JSON resourceSpans format."""
        spans = self.list_spans_for_run(run_id)
        otlp_spans: list[dict[str, Any]] = []
        for s in spans:
            try:
                attrs_dict = json.loads(s.attributes_json)
            except Exception:
                attrs_dict = {}
            otlp_attrs = [
                {"key": str(k), "value": {"stringValue": str(v)}}
                for k, v in attrs_dict.items()
            ]
            otlp_spans.append(
                {
                    "traceId": s.trace_id,
                    "spanId": s.span_id,
                    "parentSpanId": s.parent_span_id or "",
                    "name": s.name,
                    "kind": s.kind,
                    "startTimeUnixNano": str(s.start_time_unix_nano),
                    "endTimeUnixNano": str(s.end_time_unix_nano or s.start_time_unix_nano),
                    "durationMs": s.duration_ms or 0,
                    "status": {"code": s.status_code},
                    "attributes": otlp_attrs,
                }
            )
        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "tessella-companion"}},
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "tessella.telemetry", "version": "1.0.0"},
                            "spans": otlp_spans,
                        }
                    ],
                }
            ]
        }

    def get_project_metrics(self, project_id: int) -> dict[str, Any]:
        """Compute latency (p50/p95), token usage, success rate, and estimated cost for a project."""
        rows = self._conn.execute(
            """
            SELECT status, adapter_name, model_name, prompt_tokens, completion_tokens, duration_ms
            FROM runs
            WHERE project_id = ?
            """,
            (project_id,),
        ).fetchall()
        total = len(rows)
        completed = sum(1 for r in rows if r["status"] == "COMPLETED")
        failed = sum(1 for r in rows if r["status"] == "FAILED")
        durations = sorted(int(r["duration_ms"]) for r in rows if r["duration_ms"] is not None)
        p50 = durations[len(durations) // 2] if durations else 0
        p95_idx = min(len(durations) - 1, int(len(durations) * 0.95)) if durations else 0
        p95 = durations[p95_idx] if durations else 0

        total_in = sum(int(r["prompt_tokens"] or 0) for r in rows)
        total_out = sum(int(r["completion_tokens"] or 0) for r in rows)
        total_cost = sum(
            estimate_cost_usd(
                str(r["adapter_name"] or ""),
                str(r["model_name"] or ""),
                r["prompt_tokens"],
                r["completion_tokens"],
            )
            for r in rows
        )

        by_adapter: dict[str, dict[str, Any]] = {}
        for r in rows:
            ad = str(r["adapter_name"] or "noop")
            entry = by_adapter.setdefault(
                ad,
                {"runs": 0, "completed": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0},
            )
            entry["runs"] += 1
            if r["status"] == "COMPLETED":
                entry["completed"] += 1
            entry["prompt_tokens"] += int(r["prompt_tokens"] or 0)
            entry["completion_tokens"] += int(r["completion_tokens"] or 0)
            entry["cost_usd"] = round(
                entry["cost_usd"]
                + estimate_cost_usd(ad, str(r["model_name"] or ""), r["prompt_tokens"], r["completion_tokens"]),
                6,
            )

        return {
            "project_id": project_id,
            "total_runs": total,
            "completed_runs": completed,
            "failed_runs": failed,
            "success_rate": round(completed / total, 4) if total > 0 else 0.0,
            "p50_duration_ms": p50,
            "p95_duration_ms": p95,
            "total_prompt_tokens": total_in,
            "total_completion_tokens": total_out,
            "estimated_cost_usd": round(total_cost, 6),
            "by_adapter": by_adapter,
        }
