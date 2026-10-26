"""Registry of all polyglot codebase detectors."""

from __future__ import annotations

from app.services.scanner.detectors.base import BaseDetector
from app.services.scanner.detectors.dotnet import DotNetDetector
from app.services.scanner.detectors.infra import InfraDetector
from app.services.scanner.detectors.local_ai import LocalAiDetector
from app.services.scanner.detectors.node import NodeDetector
from app.services.scanner.detectors.python import PythonDetector

DEFAULT_DETECTORS: tuple[BaseDetector, ...] = (
    LocalAiDetector(),
    DotNetDetector(),
    NodeDetector(),
    PythonDetector(),
    InfraDetector(),
)

__all__ = [
    "BaseDetector",
    "DotNetDetector",
    "NodeDetector",
    "PythonDetector",
    "LocalAiDetector",
    "InfraDetector",
    "DEFAULT_DETECTORS",
]
