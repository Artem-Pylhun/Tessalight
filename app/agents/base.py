"""Runtime-agnostic coding agent adapter interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from app.models import ExecutionMode, JsonDict, ProposalType, WorkflowType


@dataclass(frozen=True, slots=True)
class AgentProposal:
    """Structured action proposed by an agent for human review."""

    proposal_type: ProposalType
    payload: JsonDict


@dataclass(frozen=True, slots=True)
class AgentRunRequest:
    """Input envelope passed to any CodingAgentAdapter implementation."""

    project_id: int
    workflow_type: WorkflowType
    execution_mode: ExecutionMode
    prompt_text: str
    working_directory: str = ""
    work_item_id: int | None = None
    native_session_id: str | None = None
    context_pack: JsonDict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AgentRunResult:
    """Normalized output returned by a CodingAgentAdapter implementation."""

    summary_text: str
    assistant_messages: list[str] = field(default_factory=list)
    native_session_id: str | None = None
    proposals: list[AgentProposal] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    model_name: str = ""


class CodingAgentAdapter(ABC):
    """Interface hiding concrete CLI runtimes (Noop, Hermes CLI, future Claude CLI)."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique adapter identifier stored on sessions and runs."""

    @abstractmethod
    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        """Execute a single workflow turn without directly mutating durable knowledge."""
