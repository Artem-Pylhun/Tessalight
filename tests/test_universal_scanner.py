"""Tests for the Universal Codebase Scanner, Polyglot Detectors, and Obsidian Note Generator."""

from __future__ import annotations

import json
from pathlib import Path

from app.services.scanner import (
    ComponentType,
    ObsidianNoteGenerator,
    UniversalScanEngine,
)
from app.services.scanner.detectors.dotnet import DotNetDetector
from app.services.scanner.detectors.local_ai import LocalAiDetector
from app.services.scanner.detectors.node import NodeDetector
from app.services.scanner.detectors.python import PythonDetector


def test_dotnet_detector_inspects_csproj_and_launchsettings(tmp_path: Path) -> None:
    proj_dir = tmp_path / "backend"
    proj_dir.mkdir()
    csproj = proj_dir / "BackendApi.csproj"
    csproj.write_text(
        """<Project Sdk="Microsoft.NET.Sdk.Web">
  <PropertyGroup>
    <TargetFramework>net8.0</TargetFramework>
  </PropertyGroup>
  <ItemGroup>
    <PackageReference Include="Microsoft.AspNetCore.OpenApi" Version="8.0.2" />
    <PackageReference Include="Microsoft.EntityFrameworkCore" Version="8.0.2" />
  </ItemGroup>
</Project>
""",
        encoding="utf-8",
    )

    props_dir = proj_dir / "Properties"
    props_dir.mkdir()
    (props_dir / "launchSettings.json").write_text(
        json.dumps({
            "profiles": {
                "http": {
                    "applicationUrl": "http://localhost:5000;https://localhost:5001"
                }
            }
        }),
        encoding="utf-8",
    )

    detector = DotNetDetector()
    assert detector.can_detect(tmp_path) is True

    components = detector.scan(tmp_path)
    assert len(components) == 1
    c = components[0]
    assert c.name == "BackendApi"
    assert c.component_type == ComponentType.BACKEND
    assert c.language == "C#"
    assert "ASP.NET Core" in str(c.framework)
    assert 5000 in c.ports
    assert c.details["target_framework"] == "net8.0"


def test_node_detector_detects_nextjs_app_router(tmp_path: Path) -> None:
    web_dir = tmp_path / "frontend"
    web_dir.mkdir()
    (web_dir / "app").mkdir()
    (web_dir / "package.json").write_text(
        json.dumps({
            "name": "diploma-client",
            "dependencies": {
                "next": "^14.2.0",
                "react": "^18.3.0",
                "tailwindcss": "^3.4.0",
            },
            "devDependencies": {
                "typescript": "^5.4.0"
            },
            "scripts": {
                "dev": "next dev",
                "build": "next build"
            }
        }),
        encoding="utf-8",
    )

    detector = NodeDetector()
    assert detector.can_detect(tmp_path) is True

    components = detector.scan(tmp_path)
    assert len(components) == 1
    c = components[0]
    assert c.name == "diploma-client"
    assert c.component_type == ComponentType.FRONTEND
    assert c.language == "TypeScript"
    assert "Next.js (App Router)" in str(c.framework)
    assert 3000 in c.ports
    assert c.start_command == "npm run dev"
    assert c.details["has_tailwind"] is True


def test_local_ai_detector_identifies_ollama_and_models(tmp_path: Path) -> None:
    (tmp_path / "appsettings.json").write_text(
        json.dumps({
            "Ollama": {
                "BaseUrl": "http://localhost:11434",
                "Model": "grok-1"
            }
        }),
        encoding="utf-8",
    )

    detector = LocalAiDetector()
    assert detector.can_detect(tmp_path) is True

    components = detector.scan(tmp_path)
    assert len(components) == 1
    c = components[0]
    assert c.component_type == ComponentType.AI_MODEL
    assert 11434 in c.ports
    assert "grok-1" in c.details["models"]


def test_universal_scan_engine_and_obsidian_generation(tmp_path: Path) -> None:
    # Setup multi-tier project: C# Backend + Next.js Frontend + Ollama Local LLM
    backend = tmp_path / "src" / "Backend"
    backend.mkdir(parents=True)
    (backend / "Backend.csproj").write_text(
        """<Project Sdk="Microsoft.NET.Sdk.Web">
  <PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>
</Project>""",
        encoding="utf-8",
    )

    frontend = tmp_path / "src" / "Frontend"
    frontend.mkdir(parents=True)
    (frontend / "package.json").write_text(
        json.dumps({
            "name": "frontend-ui",
            "dependencies": {"next": "14.0.0"},
            "scripts": {"dev": "next dev"}
        }),
        encoding="utf-8",
    )

    (tmp_path / "Modelfile").write_text("FROM qwen2.5-coder:14b\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("DATABASE_URL=\nAPI_SECRET=\n", encoding="utf-8")

    engine = UniversalScanEngine()
    topology = engine.scan(tmp_path, "DiplomaProject")

    assert topology.project_name == "DiplomaProject"
    assert len(topology.components) >= 3
    assert 3000 in topology.detected_ports
    assert 11434 in topology.detected_ports
    assert "DATABASE_URL" in topology.env_vars_detected

    generator = ObsidianNoteGenerator()
    notes = generator.generate_notes(topology, "Projects/Diploma")

    assert "Projects/Diploma/Overview.md" in notes
    assert "Projects/Diploma/Decisions.md" in notes
    assert "Projects/Diploma/Findings.md" in notes

    overview = notes["Projects/Diploma/Overview.md"]
    assert "DiplomaProject" in overview
    assert "Next.js" in overview
    assert "ASP.NET Core" in overview
    assert "http://localhost:3000" in overview

    findings = notes["Projects/Diploma/Findings.md"]
    assert "DATABASE_URL" in findings
    assert "qwen2.5-coder:14b" in findings
