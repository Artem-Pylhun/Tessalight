"""Agent runtime adapters."""

from app.agents.base import (
    AgentProposal,
    AgentRunRequest,
    AgentRunResult,
    CodingAgentAdapter,
)
from app.agents.hermes import HermesCLIAdapter
from app.agents.noop import NoopAgentAdapter

__all__ = [
    "AgentProposal",
    "AgentRunRequest",
    "AgentRunResult",
    "CodingAgentAdapter",
    "HermesCLIAdapter",
    "NoopAgentAdapter",
]
