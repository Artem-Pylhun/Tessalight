"""Deterministic Node.js, Next.js, and TypeScript project detector."""

from __future__ import annotations

import json
from pathlib import Path

from app.services.scanner.detectors.base import BaseDetector
from app.services.scanner.models import ComponentType, ScannedComponent, ScannedDependency


class NodeDetector(BaseDetector):
    @property
    def name(self) -> str:
        return "node"

    @property
    def priority(self) -> int:
        return 30

    def can_detect(self, repo_path: Path) -> bool:
        if not repo_path.exists() or not repo_path.is_dir():
            return False
        if (repo_path / "package.json").exists():
            return True
        for p in repo_path.rglob("package.json"):
            if "node_modules" not in p.parts and not any(part.startswith(".") for part in p.parts):
                return True
        return False

    def scan(self, repo_path: Path) -> list[ScannedComponent]:
        components: list[ScannedComponent] = []
        candidates: list[Path] = []

        for pkg in repo_path.rglob("package.json"):
            if "node_modules" in pkg.parts or any(part.startswith(".") for part in pkg.parts):
                continue
            candidates.append(pkg)

        for pkg_path in candidates:
            try:
                data = json.loads(pkg_path.read_text(encoding="utf-8"))
            except Exception:
                continue

            rel_dir = pkg_path.parent.relative_to(repo_path).as_posix()
            proj_name = data.get("name") or pkg_path.parent.name
            scripts = data.get("scripts", {})
            raw_deps = data.get("dependencies", {})
            raw_dev_deps = data.get("devDependencies", {})

            dependencies: list[ScannedDependency] = []
            for dep_name, ver in raw_deps.items():
                dependencies.append(ScannedDependency(name=dep_name, version=str(ver), kind="npm"))
            for dep_name, ver in raw_dev_deps.items():
                dependencies.append(ScannedDependency(name=dep_name, version=str(ver), kind="npm-dev"))

            all_dep_names = set(raw_deps.keys()) | set(raw_dev_deps.keys())

            framework = "Node.js"
            comp_type = ComponentType.BACKEND
            ports: list[int] = []

            # Framework detection
            if "next" in all_dep_names:
                is_app_router = (pkg_path.parent / "app").exists() or (pkg_path.parent / "src" / "app").exists()
                router_type = "App Router" if is_app_router else "Pages Router"
                framework = f"Next.js ({router_type})"
                comp_type = ComponentType.FRONTEND
                ports.append(3000)
            elif "vite" in all_dep_names:
                framework = "Vite"
                comp_type = ComponentType.FRONTEND
                ports.append(5173)
            elif "nuxt" in all_dep_names:
                framework = "Nuxt"
                comp_type = ComponentType.FRONTEND
                ports.append(3000)
            elif "remix" in all_dep_names:
                framework = "Remix"
                comp_type = ComponentType.FRONTEND
                ports.append(3000)
            elif "@nestjs/core" in all_dep_names:
                framework = "NestJS"
                comp_type = ComponentType.BACKEND
                ports.append(3000)
            elif "express" in all_dep_names:
                framework = "Express"
                comp_type = ComponentType.BACKEND
                ports.append(3000)
            elif "fastify" in all_dep_names:
                framework = "Fastify"
                comp_type = ComponentType.BACKEND
                ports.append(3000)
            elif "react" in all_dep_names:
                framework = "React"
                comp_type = ComponentType.FRONTEND
                ports.append(3000)

            lang = "TypeScript" if ("typescript" in all_dep_names or (pkg_path.parent / "tsconfig.json").exists()) else "JavaScript"

            start_cmd = None
            if "dev" in scripts:
                start_cmd = "npm run dev"
            elif "start" in scripts:
                start_cmd = "npm start"

            build_cmd = "npm run build" if "build" in scripts else None

            components.append(
                ScannedComponent(
                    name=proj_name,
                    component_type=comp_type,
                    language=lang,
                    framework=framework,
                    root_dir=rel_dir if rel_dir != "." else "",
                    entry_point=data.get("main") or str(pkg_path.relative_to(repo_path).as_posix()),
                    ports=tuple(ports),
                    start_command=start_cmd,
                    build_command=build_cmd,
                    dependencies=tuple(dependencies),
                    details={
                        "scripts": list(scripts.keys()),
                        "has_tailwind": "tailwindcss" in all_dep_names,
                        "has_prisma": "prisma" in all_dep_names or "@prisma/client" in all_dep_names,
                    },
                )
            )

        return components
