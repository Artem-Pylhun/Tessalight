"""Agent runtime adapters."""

from app.agents.antigravity import AgyCLIAdapter, AntigravityAgentAdapter
from app.agents.base import (
    AgentProposal,
    AgentRunRequest,
    AgentRunResult,
    CodingAgentAdapter,
)
from app.agents.hermes import HermesAgentAdapter, HermesCLIAdapter
from app.agents.noop import NoopAgentAdapter

__all__ = [
    "AgentProposal",
    "AgentRunRequest",
    "AgentRunResult",
    "AgyCLIAdapter",
    "AntigravityAgentAdapter",
    "CodingAgentAdapter",
    "HermesAgentAdapter",
    "HermesCLIAdapter",
    "NoopAgentAdapter",
]
