"""Data models for universal codebase detection, service topology, and tech-stack scanning."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class ComponentType(StrEnum):
    BACKEND = "backend"
    FRONTEND = "frontend"
    AI_MODEL = "ai_model"
    INFRASTRUCTURE = "infrastructure"
    CLI = "cli"
    LIBRARY = "library"


@dataclass(frozen=True, slots=True)
class ScannedDependency:
    name: str
    version: str | None = None
    kind: str = "direct"  # direct, dev, runtime, nuget, npm, pip, cargo


@dataclass(frozen=True, slots=True)
class ScannedComponent:
    name: str
    component_type: ComponentType
    language: str
    framework: str | None
    root_dir: str  # Relative to project root
    entry_point: str | None = None
    ports: tuple[int, ...] = field(default_factory=tuple)
    start_command: str | None = None
    build_command: str | None = None
    dependencies: tuple[ScannedDependency, ...] = field(default_factory=tuple)
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ProjectTopology:
    project_name: str
    repo_path: str
    primary_language: str
    components: tuple[ScannedComponent, ...] = field(default_factory=tuple)
    detected_ports: tuple[int, ...] = field(default_factory=tuple)
    local_ai_configs: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    env_vars_detected: tuple[str, ...] = field(default_factory=tuple)
    summary_description: str = ""
    readme_summary: str = ""
    features: tuple[str, ...] = field(default_factory=tuple)
    file_count: int = 0
    top_level: tuple[str, ...] = field(default_factory=tuple)
    tooling: tuple[str, ...] = field(default_factory=tuple)
    tests_detected: bool = False
    todo_count: int = 0
    fixme_count: int = 0
