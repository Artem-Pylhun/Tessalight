"""Universal Codebase Scanning Engine coordinating all language and framework detectors."""

from __future__ import annotations

import os
import re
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

        file_count, top_level, tooling, tests_detected, todo_count, fixme_count = _survey_repo(resolved_repo)

        # Determine primary language & summary
        languages = [c.language for c in all_components if c.component_type in (ComponentType.BACKEND, ComponentType.FRONTEND)]
        primary_lang = languages[0] if languages else (all_components[0].language if all_components else "Unknown (no manifest files detected)")

        parts: list[str] = []
        for c in all_components:
            if c.framework:
                parts.append(f"{c.language} ({c.framework})")
            else:
                parts.append(c.language)

        summary = " + ".join(parts) if parts else "Unknown (no manifest files detected)"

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
            file_count=file_count,
            top_level=top_level,
            tooling=tooling,
            tests_detected=tests_detected,
            todo_count=todo_count,
            fixme_count=fixme_count,
        )


_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", "dist", "build", "target", "bin", "obj", ".idea", ".vscode", ".next", ".tox",
})
_SOURCE_EXTS = frozenset({
    ".py", ".js", ".jsx", ".ts", ".tsx", ".cs", ".go", ".rs", ".java", ".kt", ".rb", ".php",
    ".c", ".cpp", ".h", ".swift", ".sh", ".html", ".css", ".vue", ".svelte",
})
_TOOLING_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Ruff", ("ruff.toml", ".ruff.toml")),
    ("mypy", ("mypy.ini", ".mypy.ini")),
    ("flake8", (".flake8",)),
    ("pre-commit", (".pre-commit-config.yaml",)),
    ("ESLint", (".eslintrc", ".eslintrc.js", ".eslintrc.json", "eslint.config.js", "eslint.config.mjs")),
    ("Prettier", (".prettierrc", ".prettierrc.json", "prettier.config.js")),
    ("TypeScript", ("tsconfig.json",)),
    ("EditorConfig", (".editorconfig",)),
    ("Docker", ("Dockerfile", "docker-compose.yml", "docker-compose.yaml")),
    ("GitHub Actions", (".github/workflows",)),
    ("Makefile", ("Makefile",)),
)
_MAX_WALK_FILES = 20000
_MAX_TODO_FILES = 2000
_TODO_RE = re.compile(r"\b(TODO|FIXME)\b")


def _survey_repo(repo: Path) -> tuple[int, tuple[str, ...], tuple[str, ...], bool, int, int]:
    """Bounded, read-only survey: file count, top-level listing, tooling, tests, TODO/FIXME counts."""
    try:
        top = sorted(
            (e for e in repo.iterdir() if e.name != ".git"),
            key=lambda e: (not e.is_dir(), e.name.lower()),
        )
    except OSError:
        top = []
    top_level = tuple(f"{e.name}/" if e.is_dir() else e.name for e in top[:30])

    tooling: list[str] = []
    for label, markers in _TOOLING_MARKERS:
        if any((repo / m).exists() for m in markers):
            tooling.append(label)
    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        try:
            txt = pyproject.read_text(encoding="utf-8", errors="replace")
            for label, needle in (("Ruff", "[tool.ruff"), ("mypy", "[tool.mypy"), ("pytest", "[tool.pytest")):
                if needle in txt and label not in tooling:
                    tooling.append(label)
        except OSError:
            pass

    file_count = 0
    tests_detected = False
    todo = fixme = 0
    scanned_files = 0
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        if Path(root) != repo and Path(root).name in ("tests", "test", "__tests__", "spec"):
            tests_detected = True
        for fname in files:
            file_count += 1
            if file_count >= _MAX_WALK_FILES:
                break
            fpath = Path(root) / fname
            if (fname.startswith("test_") and fname.endswith(".py")) or ".test." in fname or ".spec." in fname:
                tests_detected = True
            if fpath.suffix.lower() in _SOURCE_EXTS and scanned_files < _MAX_TODO_FILES:
                scanned_files += 1
                try:
                    if fpath.stat().st_size > 512_000:
                        continue
                    for m in _TODO_RE.finditer(fpath.read_text(encoding="utf-8", errors="ignore")):
                        if m.group(1) == "TODO":
                            todo += 1
                        else:
                            fixme += 1
                except OSError:
                    continue
        if file_count >= _MAX_WALK_FILES:
            break
    return file_count, top_level, tuple(tooling), tests_detected, todo, fixme
