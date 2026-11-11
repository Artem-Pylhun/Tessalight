"""Generates durable Obsidian documentation notes from scanned project topology."""

from __future__ import annotations

from app.services.scanner.models import ComponentType, ProjectTopology


class ObsidianNoteGenerator:
    """Produces structured, human-curated Markdown notes from scanned topology."""

    @staticmethod
    def is_minimal(topology: ProjectTopology) -> bool:
        """True when the scan detected essentially nothing beyond the file listing."""
        return not (
            topology.components
            or topology.env_vars_detected
            or topology.tooling
            or topology.local_ai_configs
            or topology.todo_count
            or topology.fixme_count
            or topology.tests_detected
        )

    @staticmethod
    def has_decisions(topology: ProjectTopology) -> bool:
        return bool(topology.components or topology.tooling)

    @staticmethod
    def _test_frameworks(topology: ProjectTopology) -> list[str]:
        found: list[str] = []
        for c in topology.components:
            tf = c.details.get("test_framework") if c.details else None
            if tf and str(tf) not in found:
                found.append(str(tf))
        return found

    @classmethod
    def has_findings(cls, topology: ProjectTopology) -> bool:
        return bool(
            topology.env_vars_detected
            or topology.local_ai_configs
            or topology.todo_count
            or topology.fixme_count
            or cls._test_frameworks(topology)
            or (topology.components and not topology.tests_detected)
        )

    @classmethod
    def generate_overview(cls, topology: ProjectTopology) -> str:
        lines: list[str] = [
            f"# {topology.project_name} — Project Overview",
            "",
        ]

        if topology.readme_summary:
            lines.extend([
                f"> {topology.readme_summary}",
                "",
            ])

        if topology.components:
            lines.append(f"**Architecture**: {topology.summary_description}")
            lines.append(f"**Primary Stack**: {topology.primary_language}")
        else:
            lines.append("**Primary Stack**: Unknown (no manifest files detected)")
        lines.append(f"**Repository Path**: `{topology.repo_path}`")
        if topology.file_count:
            lines.append(f"**Files**: {topology.file_count}")
        lines.append("")

        if topology.top_level:
            lines.extend(["## Top-level Contents", ""])
            for entry in topology.top_level:
                lines.append(f"- `{entry}`")
            lines.append("")

        if cls.is_minimal(topology):
            lines.extend([
                "Little to scan yet — re-run Scan repo after adding code.",
                "",
            ])
            return "\n".join(lines).rstrip("\n") + "\n"

        if topology.features:
            lines.extend([
                "## Key Capabilities & Features",
                "",
            ])
            for feat in topology.features:
                lines.append(f"- {feat}")
            lines.append("")

        if topology.components:
            lines.extend([
                "## Subsystems & Components",
                "",
                "| Component | Layer | Language / Framework | Root Dir | Ports | Run Command |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ])
            for c in topology.components:
                ports_str = ", ".join(str(p) for p in c.ports) if c.ports else "—"
                cmd_str = f"`{c.start_command}`" if c.start_command else "—"
                dir_str = f"`{c.root_dir}`" if c.root_dir else "`(root)`"
                lines.append(
                    f"| **{c.name}** | `{c.component_type}` | {c.language} ({c.framework or 'native'}) | {dir_str} | {ports_str} | {cmd_str} |"
                )
            lines.append("")

        start_commands = [c.start_command for c in topology.components if c.start_command]
        if start_commands:
            lines.extend(["## Quick Start", "", "```bash"])
            for cmd in start_commands:
                lines.append(f"# {cmd}")
                lines.append(cmd)
            lines.extend(["```", ""])

        if topology.detected_ports:
            lines.extend(["## Local Network Ports", ""])
            for p in topology.detected_ports:
                lines.append(f"- `http://localhost:{p}`")
            lines.append("")

        return "\n".join(lines).rstrip("\n") + "\n"

    @classmethod
    def generate_decisions(cls, topology: ProjectTopology) -> str:
        lines: list[str] = [
            f"# {topology.project_name} — Architectural Decisions",
            "",
            "Detected from repository manifests and config files. Review and curate before relying on it.",
            "",
        ]

        if topology.components:
            lines.extend(["## Detected Stack & Frameworks", ""])
            for c in topology.components:
                lines.extend([
                    f"### {c.name} ({c.framework or c.language})",
                    f"- **Role**: {c.component_type.capitalize()} layer",
                    f"- **Directory**: `{c.root_dir or '.'}`",
                ])
                if c.build_command:
                    lines.append(f"- **Build System**: `{c.build_command}`")
                if c.details:
                    for k, v in c.details.items():
                        if isinstance(v, list) and v:
                            lines.append(f"- **{k.replace('_', ' ').capitalize()}**: {', '.join(str(x) for x in v[:8])}")
                        elif isinstance(v, (str, bool, int)):
                            lines.append(f"- **{k.replace('_', ' ').capitalize()}**: `{v}`")
                lines.append("")

        if topology.tooling:
            lines.extend(["## Detected Tooling & Conventions", ""])
            for t in topology.tooling:
                lines.append(f"- {t}")
            lines.append("")

        return "\n".join(lines).rstrip("\n") + "\n"

    @classmethod
    def generate_findings(cls, topology: ProjectTopology) -> str:
        lines: list[str] = [
            f"# {topology.project_name} — Findings & Prerequisites",
            "",
            "Detected from the repository scan.",
            "",
        ]

        if topology.env_vars_detected:
            lines.extend([
                "## Environment Variables",
                "",
                "The following environment variables were detected in `.env.example` / `.env.template`:",
                "",
            ])
            for ev in topology.env_vars_detected:
                lines.append(f"- [ ] `{ev}`")
            lines.append("")

        test_fws = cls._test_frameworks(topology)
        if test_fws or (topology.components and not topology.tests_detected):
            lines.extend(["## Test Suite & Verification", ""])
            if test_fws:
                lines.append(f"- Test framework detected: {', '.join(f'`{t}`' for t in test_fws)}.")
            else:
                lines.append("- Tests: Not detected (no tests directory or test files found).")
            lines.append("")

        if topology.local_ai_configs:
            lines.extend(["## Local AI & LLM Inference", ""])
            for cfg in topology.local_ai_configs:
                provider = cfg.get("provider", "Local LLM")
                models = cfg.get("models", [])
                lines.append(f"- **Inference Provider**: {provider}")
                if models:
                    lines.append(f"- **Required Models**: {', '.join(models)}")
            lines.append("")

        if topology.todo_count or topology.fixme_count:
            lines.extend([
                "## Open Markers",
                "",
                f"- `TODO` comments: {topology.todo_count}",
                f"- `FIXME` comments: {topology.fixme_count}",
                "",
            ])

        return "\n".join(lines).rstrip("\n") + "\n"

    def generate_notes(
        self,
        topology: ProjectTopology,
        folder_prefix: str,
    ) -> dict[str, str]:
        """Return dict of relative note paths to markdown contents."""
        from app.security import redact_secrets

        clean_prefix = folder_prefix.strip().strip("/")
        notes = {f"{clean_prefix}/Overview.md": self.generate_overview(topology)}
        if not self.is_minimal(topology):
            if self.has_decisions(topology):
                notes[f"{clean_prefix}/Decisions.md"] = self.generate_decisions(topology)
            if self.has_findings(topology):
                notes[f"{clean_prefix}/Findings.md"] = self.generate_findings(topology)
        return {path: redact_secrets(body)[0] for path, body in notes.items()}
