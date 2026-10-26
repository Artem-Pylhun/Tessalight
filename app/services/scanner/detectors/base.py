"""Abstract base detector interface for universal codebase scanner."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from app.services.scanner.models import ScannedComponent


class BaseDetector(ABC):
    """Base interface implemented by all polyglot framework detectors."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique identifier of the detector."""

    @property
    def priority(self) -> int:
        """Execution priority (lower runs earlier)."""
        return 100

    @abstractmethod
    def can_detect(self, repo_path: Path) -> bool:
        """Fast check to determine if this detector applies to the repository."""

    @abstractmethod
    def scan(self, repo_path: Path) -> list[ScannedComponent]:
        """Perform deterministic AST/manifest inspection and return discovered components."""
