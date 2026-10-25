"""Deterministic offline NoopAgentAdapter for M1 validation and testing."""

from __future__ import annotations

import uuid

from app.agents.base import AgentRunRequest, AgentRunResult, CodingAgentAdapter


class NoopAgentAdapter(CodingAgentAdapter):
    """Safe no-op adapter that performs zero filesystem, network, or LLM operations."""

    @property
    def name(self) -> str:
        return "noop"

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        session_id = request.native_session_id or f"noop-{uuid.uuid4().hex[:12]}"
        summary = (
            f"[noop] Executed workflow={request.workflow_type} "
            f"mode={request.execution_mode} project_id={request.project_id}"
        )
        message = (
            f"NoopAgentAdapter processed {request.workflow_type} request in "
            f"{request.execution_mode} mode."
        )
        return AgentRunResult(
            summary_text=summary,
            assistant_messages=[message],
            native_session_id=session_id,
            proposals=[],
            questions=[],
            prompt_tokens=0,
            completion_tokens=0,
            model_name="noop-deterministic",
        )
