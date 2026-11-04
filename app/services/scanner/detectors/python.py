"""Deterministic Python project and web framework detector."""

from __future__ import annotations

from pathlib import Path
import tomllib

from app.services.scanner.detectors.base import BaseDetector
from app.services.scanner.models import ComponentType, ScannedComponent, ScannedDependency


class PythonDetector(BaseDetector):
    @property
    def name(self) -> str:
        return "python"

    @property
    def priority(self) -> int:
        return 40

    def can_detect(self, repo_path: Path) -> bool:
        if not repo_path.exists() or not repo_path.is_dir():
            return False
        return any(
            (repo_path / name).exists()
            for name in ("pyproject.toml", "requirements.txt", "setup.py", "Pipfile")
        )

    def scan(self, repo_path: Path) -> list[ScannedComponent]:
        components: list[ScannedComponent] = []
        pyproject = repo_path / "pyproject.toml"
        requirements = repo_path / "requirements.txt"

        deps: list[ScannedDependency] = []
        dep_names: set[str] = set()
        proj_name = repo_path.name
        pkg_manager = "pip"

        if pyproject.exists():
            try:
                data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
                project_sec = data.get("project", {})
                if project_sec.get("name"):
                    proj_name = project_sec["name"]
                for d in project_sec.get("dependencies", []):
                    clean_name = d.split("=")[0].split(">")[0].split("<")[0].split("~")[0].strip()
                    deps.append(ScannedDependency(name=clean_name, kind="pyproject"))
                    dep_names.add(clean_name.lower())

                if "tool" in data:
                    if "uv" in data["tool"]:
                        pkg_manager = "uv"
                    elif "poetry" in data["tool"]:
                        pkg_manager = "poetry"
            except Exception:
                pass

        if requirements.exists():
            try:
                for line in requirements.read_text(encoding="utf-8").splitlines():
                    trimmed = line.strip()
                    if not trimmed or trimmed.startswith("#") or trimmed.startswith("-"):
                        continue
                    clean_name = trimmed.split("=")[0].split(">")[0].split("<")[0].split("~")[0].strip()
                    if clean_name.lower() not in dep_names:
                        deps.append(ScannedDependency(name=clean_name, kind="requirements"))
                        dep_names.add(clean_name.lower())
            except Exception:
                pass

        framework = "Python"
        comp_type = ComponentType.BACKEND
        ports: list[int] = []
        start_cmd = None

        cli_entry = None
        if (repo_path / "app" / "cli.py").exists():
            cli_entry = "python -m app.cli check"
        elif (repo_path / "cli.py").exists():
            cli_entry = "python cli.py"

        if "fastapi" in dep_names:
            framework = "FastAPI"
            ports.append(8000)
            start_cmd = f"{pkg_manager} run uvicorn app.main:app --reload" if pkg_manager != "pip" else "uvicorn app.main:app --reload"
        elif "django" in dep_names:
            framework = "Django"
            ports.append(8000)
            start_cmd = "python manage.py runserver"
        elif "flask" in dep_names:
            framework = "Flask"
            ports.append(5000)
            start_cmd = "flask run"
        elif "litestar" in dep_names:
            framework = "Litestar"
            ports.append(8000)
        elif cli_entry:
            framework = "CLI Application"
            comp_type = ComponentType.BACKEND
            start_cmd = cli_entry
        else:
            comp_type = ComponentType.LIBRARY

        details_dict: dict[str, Any] = {
            "package_manager": pkg_manager,
            "key_dependencies": [d.name for d in deps[:8]] if deps else ["standard-library"],
        }
        if (repo_path / "tests").exists():
            details_dict["test_framework"] = "pytest" if "pytest" in dep_names else "unittest"
        if cli_entry:
            details_dict["cli_entry_point"] = cli_entry

        components.append(
            ScannedComponent(
                name=proj_name,
                component_type=comp_type,
                language="Python",
                framework=framework,
                root_dir="",
                entry_point="main.py" if (repo_path / "main.py").exists() else ("app/main.py" if (repo_path / "app/main.py").exists() else ("app/cli.py" if (repo_path / "app/cli.py").exists() else None)),
                ports=tuple(ports),
                start_command=start_cmd,
                build_command=None,
                dependencies=tuple(deps),
                details=details_dict,
            )
        )
        return components
