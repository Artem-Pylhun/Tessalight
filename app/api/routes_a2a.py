"""Localhost Agent-to-Agent (A2A) protocol facade mapping Tessella Runs to A2A Tasks."""

from __future__ import annotations

from dataclasses import dataclass, field
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.agents.noop import NoopAgentAdapter
from app.api.deps import get_db, get_settings
from app.config import Settings
from app.models import ExecutionMode, Run, RunStatus, WorkflowType
from app.services.projects import ProjectService
from app.services.runs import RunService

router = APIRouter(tags=["a2a"])

RUN_STATUS_TO_A2A_STATE: dict[RunStatus, str] = {
    RunStatus.QUEUED: "submitted",
    RunStatus.RUNNING: "working",
    RunStatus.PAUSED_ON_USER: "input-required",
    RunStatus.COMPLETED: "completed",
    RunStatus.FAILED: "failed",
    RunStatus.CANCELLED: "canceled",
}


def map_run_status_to_a2a_state(status: RunStatus | str) -> str:
    resolved = RunStatus(str(status))
    return RUN_STATUS_TO_A2A_STATE.get(resolved, "unknown")


@dataclass(frozen=True)
class A2AMessageEnvelope:
    task_id: str
    context_id: str
    state: str
    role: str = "agent"
    parts: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_run(cls, run: Run) -> A2AMessageEnvelope:
        state = map_run_status_to_a2a_state(run.status)
        text = run.summary_text or run.error_message or run.prompt_text or ""
        return cls(
            task_id=str(run.id),
            context_id=f"project-{run.project_id}-wi-{run.work_item_id or 0}",
            state=state,
            role="agent",
            parts=[{"type": "text", "text": text}],
            artifacts=(
                [{"name": "summary", "parts": [{"type": "text", "text": run.summary_text}]}]
                if run.summary_text
                else []
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.task_id,
            "contextId": self.context_id,
            "status": {
                "state": self.state,
                "message": {
                    "role": self.role,
                    "parts": self.parts,
                },
            },
            "artifacts": self.artifacts,
        }


def build_agent_card(settings: Settings) -> dict[str, Any]:
    return {
        "name": "Tessella Project Companion",
        "description": "Local-first, human-gated multi-agent software engineering companion.",
        "url": f"http://{settings.host}:{settings.port}/a2a",
        "version": "1.0.0",
        "capabilities": {
            "streaming": True,
            "pushNotifications": False,
            "stateTransitionHistory": True,
        },
        "skills": [
            {
                "id": "research",
                "name": "Repository & Obsidian Research",
                "description": "Read-only research over Git repositories and path-jailed Obsidian notes.",
            },
            {
                "id": "plan",
                "name": "Structured Implementation Planning",
                "description": "Decompose work items into verifiable DAG steps with files_hint and acceptance_criteria.",
            },
            {
                "id": "review",
                "name": "Automated Diff & Security Review",
                "description": "Inspect worktree diffs in READ_ONLY mode and emit inline PR review comments.",
            },
        ],
    }


def handle_a2a_jsonrpc(
    conn: sqlite3.Connection,
    settings: Settings,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Process an A2A JSON-RPC 2.0 request (tasks/send, tasks/get, tasks/cancel)."""
    req_id = payload.get("id")
    method = str(payload.get("method") or "").strip()
    params = payload.get("params") or {}

    run_svc = RunService(conn, settings=settings)

    if method == "tasks/send":
        proj_svc = ProjectService(conn, settings)
        project_id = params.get("project_id")
        if project_id is None:
            focused = proj_svc.get_focused_project()
            if focused is None:
                projects = proj_svc.list_projects()
                if not projects:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "No project registered."},
                    }
                project_id = projects[0].id
            else:
                project_id = focused.id

        msg = params.get("message") or {}
        parts = msg.get("parts") or []
        prompt_text = "\n".join(
            str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("text")
        ).strip()
        if not prompt_text:
            prompt_text = str(params.get("prompt") or "A2A task").strip()

        workflow_raw = str(params.get("workflow_type") or WorkflowType.RESEARCH)
        run = run_svc.create_run(
            project_id=int(project_id),
            work_item_id=int(params["work_item_id"]) if params.get("work_item_id") is not None else None,
            workflow_type=WorkflowType(workflow_raw),
            execution_mode=ExecutionMode.READ_ONLY,
            adapter_name=str(params.get("adapter_name") or "noop"),
            prompt_text=prompt_text,
            start_immediately=True,
        )
        if params.get("execute_sync", True):
            run = run_svc.execute_with_adapter(run.id, NoopAgentAdapter())
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": A2AMessageEnvelope.from_run(run).to_dict(),
        }

    if method == "tasks/get":
        raw_tid = str(params.get("id") or params.get("task_id") or "").strip()
        if not raw_tid.isdigit():
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Invalid task id: {raw_tid!r}"},
            }
        run = run_svc.get_run(int(raw_tid))
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": A2AMessageEnvelope.from_run(run).to_dict(),
        }

    if method == "tasks/cancel":
        raw_tid = str(params.get("id") or params.get("task_id") or "").strip()
        if not raw_tid.isdigit():
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Invalid task id: {raw_tid!r}"},
            }
        run = run_svc.cancel_run(int(raw_tid))
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": A2AMessageEnvelope.from_run(run).to_dict(),
        }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Unsupported A2A method: {method!r}"},
    }


@router.get("/.well-known/agent.json")
def get_agent_card_endpoint(
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    return JSONResponse(build_agent_card(settings))


@router.post("/a2a")
async def post_a2a_endpoint(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    payload = await request.json()
    resp = handle_a2a_jsonrpc(conn, settings, payload)
    return JSONResponse(resp)
