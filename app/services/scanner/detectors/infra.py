"""Deterministic Infrastructure and Docker container detector."""

from __future__ import annotations

from pathlib import Path
import re

from app.services.scanner.detectors.base import BaseDetector
from app.services.scanner.models import ComponentType, ScannedComponent

_COMPOSE_PORT_PATTERN = re.compile(r"['\"]?(\d{2,5}):(\d{2,5})['\"]?")


class InfraDetector(BaseDetector):
    @property
    def name(self) -> str:
        return "infra"

    @property
    def priority(self) -> int:
        return 90

    def can_detect(self, repo_path: Path) -> bool:
        if not repo_path.exists() or not repo_path.is_dir():
            return False
        return any(
            (repo_path / name).exists()
            for name in (
                "docker-compose.yml",
                "docker-compose.yaml",
                "compose.yaml",
                "compose.yml",
                "Dockerfile",
            )
        )

    def scan(self, repo_path: Path) -> list[ScannedComponent]:
        components: list[ScannedComponent] = []
        compose_candidates = [
            repo_path / "docker-compose.yml",
            repo_path / "docker-compose.yaml",
            repo_path / "compose.yaml",
            repo_path / "compose.yml",
        ]

        for compose_file in compose_candidates:
            if not compose_file.exists():
                continue
            try:
                content = compose_file.read_text(encoding="utf-8")
                ports: list[int] = []
                for host_p, _ in _COMPOSE_PORT_PATTERN.findall(content):
                    p = int(host_p)
                    if p not in ports:
                        ports.append(p)

                components.append(
                    ScannedComponent(
                        name="Docker Compose Services",
                        component_type=ComponentType.INFRASTRUCTURE,
                        language="Docker",
                        framework="Docker Compose",
                        root_dir="",
                        entry_point=compose_file.name,
                        ports=tuple(ports),
                        start_command=f"docker compose -f {compose_file.name} up",
                        build_command=f"docker compose -f {compose_file.name} build",
                        details={"ports_mapped": ports},
                    )
                )
            except Exception:
                pass

        return components
