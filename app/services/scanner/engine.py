"""Universal Codebase Scanning Engine coordinating all language and framework detectors."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from app.services.scanner.detectors import DEFAULT_DETECTORS, BaseDetector
from app.services.scanner.models import ComponentType, ProjectTopology, ScannedComponent


class UniversalScanEngine:
    """Deterministic, zero-cloud polyglot codebase analyzer."""

    def __init__(self, detectors: Sequence[BaseDetector] | None = None) -> None:
        self._detectors = sorted(
            list(detectors if detectors is not None else DEFAULT_DETECTORS),
            key=lambda d: d.priority,
        )

    def scan(self, repo_path: Path, project_name: str) -> ProjectTopology:
        resolved_repo = repo_path.resolve()
        if not resolved_repo.exists() or not resolved_repo.is_dir():
            return ProjectTopology(
                project_name=project_name,
                repo_path=str(resolved_repo),
                primary_language="Unknown",
                summary_description=f"Directory does not exist: {resolved_repo}",
            )

        all_components: list[ScannedComponent] = []
        all_ports: list[int] = []
        local_ai_configs: list[dict] = []
        env_vars: list[str] = []

        # Execute registered detectors
        for detector in self._detectors:
            if detector.can_detect(resolved_repo):
                discovered = detector.scan(resolved_repo)
                for comp in discovered:
                    all_components.append(comp)
                    for p in comp.ports:
                        if p not in all_ports:
                            all_ports.append(p)
                    if comp.component_type == ComponentType.AI_MODEL:
                        local_ai_configs.append(comp.details)

        # Detect environment variable names from .env.example / .env.template
        for env_cand in (resolved_repo / ".env.example", resolved_repo / ".env.template"):
            if env_cand.exists():
                try:
                    for line in env_cand.read_text(encoding="utf-8").splitlines():
                        trimmed = line.strip()
                        if trimmed and not trimmed.startswith("#") and "=" in trimmed:
                            var_name = trimmed.split("=", 1)[0].strip()
                            if var_name and var_name not in env_vars:
                                env_vars.append(var_name)
                except Exception:
                    pass

        # Parse README.md for rich project description and key features
        readme_summary = ""
        features: list[str] = []
        for rd_name in ("README.md", "readme.md", "README"):
            rd_cand = resolved_repo / rd_name
            if rd_cand.exists() and rd_cand.is_file():
                try:
                    rd_lines = rd_cand.read_text(encoding="utf-8", errors="replace").splitlines()
                    para_chunks: list[str] = []
                    in_features = False
                    for line in rd_lines:
                        s = line.strip()
                        if s.startswith("# ") and not readme_summary:
                            continue
                        if s.lower().startswith("## feature") or s.lower().startswith("## key feature") or s.lower().startswith("## capabilities"):
                            in_features = True
                            continue
                        elif s.startswith("## ") and in_features:
                            in_features = False

                        if in_features:
                            if s.startswith(("-", "*")) and len(s) > 2:
                                if s.startswith(("- **", "* **")):
                                    clean_f = "**" + s[4:].strip()
                                else:
                                    clean_f = s.lstrip("-* ").strip()
                                if clean_f and clean_f not in features:
                                    features.append(clean_f)
                        elif not readme_summary:
                            if s and not s.startswith("---") and not s.startswith("[!") and not s.startswith("```"):
                                para_chunks.append(s)
                            elif para_chunks and not s:
                                readme_summary = " ".join(para_chunks)
                                para_chunks = []
                    if para_chunks and not readme_summary:
                        readme_summary = " ".join(para_chunks)
                except Exception:
                    pass
                break

        # Determine primary language & summary
        languages = [c.language for c in all_components if c.component_type in (ComponentType.BACKEND, ComponentType.FRONTEND)]
        primary_lang = languages[0] if languages else (all_components[0].language if all_components else "Polyglot")

        parts: list[str] = []
        for c in all_components:
            if c.framework:
                parts.append(f"{c.language} ({c.framework})")
            else:
                parts.append(c.language)

        summary = " + ".join(parts) if parts else "Generic Repository"

        return ProjectTopology(
            project_name=project_name,
            repo_path=str(resolved_repo),
            primary_language=primary_lang,
            components=tuple(all_components),
            detected_ports=tuple(sorted(all_ports)),
            local_ai_configs=tuple(local_ai_configs),
            env_vars_detected=tuple(env_vars),
            summary_description=summary,
            readme_summary=readme_summary,
            features=tuple(features[:8]),
        )
