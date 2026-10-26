"""Deterministic C# and .NET solution/project detector."""

from __future__ import annotations

import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from app.services.scanner.detectors.base import BaseDetector
from app.services.scanner.models import ComponentType, ScannedComponent, ScannedDependency

_PORT_PATTERN = re.compile(r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0):(\d+)")


class DotNetDetector(BaseDetector):
    @property
    def name(self) -> str:
        return "dotnet"

    @property
    def priority(self) -> int:
        return 20

    def can_detect(self, repo_path: Path) -> bool:
        if not repo_path.exists() or not repo_path.is_dir():
            return False
        return any(repo_path.glob("*.sln")) or any(repo_path.rglob("*.csproj"))

    def scan(self, repo_path: Path) -> list[ScannedComponent]:
        components: list[ScannedComponent] = []
        csproj_files = list(repo_path.rglob("*.csproj"))

        for csproj in csproj_files:
            rel_dir = csproj.parent.relative_to(repo_path).as_posix()
            proj_name = csproj.stem

            tfm = "unknown"
            dependencies: list[ScannedDependency] = []
            is_aspnet = False
            is_blazor = False

            try:
                tree = ET.parse(csproj)
                root = tree.getroot()

                # Detect target framework
                for tfm_node in root.findall(".//TargetFramework"):
                    if tfm_node.text:
                        tfm = tfm_node.text.strip()
                        break
                if tfm == "unknown":
                    for tfms_node in root.findall(".//TargetFrameworks"):
                        if tfms_node.text:
                            tfm = tfms_node.text.strip().split(";")[0]
                            break

                # Detect Sdk attribute
                sdk_attr = root.attrib.get("Sdk", "")
                if "Microsoft.NET.Sdk.Web" in sdk_attr:
                    is_aspnet = True
                if "Microsoft.NET.Sdk.BlazorWebAssembly" in sdk_attr:
                    is_blazor = True

                # Parse PackageReference
                for pkg in root.findall(".//PackageReference"):
                    inc = pkg.attrib.get("Include", "")
                    ver = pkg.attrib.get("Version", None)
                    if inc:
                        dependencies.append(ScannedDependency(name=inc, version=ver, kind="nuget"))
                        if "AspNetCore" in inc:
                            is_aspnet = True
                        if "Blazor" in inc:
                            is_blazor = True
            except Exception:
                pass

            # Detect configured ports from Properties/launchSettings.json
            ports: list[int] = []
            launch_settings = csproj.parent / "Properties" / "launchSettings.json"
            if launch_settings.exists():
                try:
                    data = json.loads(launch_settings.read_text(encoding="utf-8"))
                    profiles = data.get("profiles", {})
                    for p_info in profiles.values():
                        app_url = p_info.get("applicationUrl", "")
                        for port_str in _PORT_PATTERN.findall(app_url):
                            p = int(port_str)
                            if p not in ports:
                                ports.append(p)
                except Exception:
                    pass

            comp_type = ComponentType.BACKEND if is_aspnet else (ComponentType.FRONTEND if is_blazor else ComponentType.LIBRARY)
            framework_name = "ASP.NET Core" if is_aspnet else ("Blazor" if is_blazor else f".NET ({tfm})")

            components.append(
                ScannedComponent(
                    name=proj_name,
                    component_type=comp_type,
                    language="C#",
                    framework=framework_name,
                    root_dir=rel_dir if rel_dir != "." else "",
                    entry_point=str(csproj.relative_to(repo_path).as_posix()),
                    ports=tuple(ports),
                    start_command=f"dotnet run --project {csproj.name}" if is_aspnet else None,
                    build_command="dotnet build",
                    dependencies=tuple(dependencies),
                    details={"target_framework": tfm, "is_aspnet": is_aspnet},
                )
            )

        return components
