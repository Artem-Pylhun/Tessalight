"""Generates durable Obsidian documentation notes from scanned project topology."""

from __future__ import annotations

from app.services.scanner.models import ComponentType, ProjectTopology


class ObsidianNoteGenerator:
    """Produces structured, human-curated Markdown notes from scanned topology."""

    @staticmethod
    def generate_overview(topology: ProjectTopology) -> str:
        lines: list[str] = [
            f"# {topology.project_name} — Project Overview",
            "",
        ]

        if topology.readme_summary:
            lines.extend([
                f"> {topology.readme_summary}",
                "",
            ])

        lines.extend([
            f"**Architecture**: {topology.summary_description}",
            f"**Primary Stack**: {topology.primary_language}",
            f"**Repository Path**: `{topology.repo_path}`",
            "",
        ])

        if topology.features:
            lines.extend([
                "## Key Capabilities & Features",
                "",
            ])
            for feat in topology.features:
                lines.append(f"- {feat}")
            lines.append("")

        lines.extend([
            "## Subsystems & Components",
            "",
            "| Component | Layer | Language / Framework | Root Dir | Ports | Run Command |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
        ])

        if topology.components:
            for c in topology.components:
                ports_str = ", ".join(str(p) for p in c.ports) if c.ports else "—"
                cmd_str = f"`{c.start_command}`" if c.start_command else "—"
                dir_str = f"`{c.root_dir}`" if c.root_dir else "`(root)`"
                lines.append(
                    f"| **{c.name}** | `{c.component_type}` | {c.language} ({c.framework or 'native'}) | {dir_str} | {ports_str} | {cmd_str} |"
                )
        else:
            lines.append("| *(generic)* | `library` | Standard Codebase | `(root)` | — | — |")

        lines.extend([
            "",
            "## Quick Start",
            "",
        ])

        start_commands = [c.start_command for c in topology.components if c.start_command]
        if start_commands:
            lines.append("```bash")
            for cmd in start_commands:
                lines.append(f"# {cmd}")
                lines.append(cmd)
            lines.append("```")
        else:
            lines.append("No automated entry point detected. Review dependencies below.")

        if topology.detected_ports:
            lines.extend([
                "",
                "## Local Network Ports",
                "",
            ])
            for p in topology.detected_ports:
                lines.append(f"- `http://localhost:{p}`")

        return "\n".join(lines) + "\n"

    @staticmethod
    def generate_decisions(topology: ProjectTopology) -> str:
        lines: list[str] = [
            f"# {topology.project_name} — Architectural Decisions",
            "",
            "This document records detected framework choices, conventions, and architectural constraints.",
            "",
            "## 1. Primary Stack & Framework Decisions",
            "",
        ]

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

        lines.extend([
            "## 2. Architectural Principles & Constraints",
            "",
            "- **Local-First & Cost-Free**: Operate entirely without paid cloud APIs, cloud databases, or external microservices.",
            "- **Safe Subprocess Execution**: External commands must use fixed argument arrays (`shell=False`) without dynamic shell interpolation.",
            "- **Automated Verification**: All new behavior and refactorings must be verified with automated test suites before merging.",
            "",
        ])

        return "\n".join(lines) + "\n"

    @staticmethod
    def generate_findings(topology: ProjectTopology) -> str:
        lines: list[str] = [
            f"# {topology.project_name} — Findings & Prerequisites",
            "",
            "## Environment Variables",
            "",
        ]

        if topology.env_vars_detected:
            lines.append("The following environment variables were detected in `.env.example`:")
            lines.append("")
            for ev in topology.env_vars_detected:
                lines.append(f"- [ ] `{ev}`")
        else:
            lines.append("No `.env.example` required — tool operates in local-first mode without external API keys or cloud credentials.")

        has_tests = any(c.details.get("test_framework") for c in topology.components if c.details)
        if has_tests:
            lines.extend([
                "",
                "## Test Suite & Verification",
                "",
                "- Automated test framework detected (`pytest`).",
                "- Recommended verification command: `pytest` or `python -m pytest`.",
            ])

        if topology.local_ai_configs:
            lines.extend([
                "",
                "## Local AI & LLM Inference",
                "",
            ])
            for cfg in topology.local_ai_configs:
                provider = cfg.get("provider", "Local LLM")
                models = cfg.get("models", [])
                lines.append(f"- **Inference Provider**: {provider}")
                if models:
                    lines.append(f"- **Required Models**: {', '.join(models)}")

        return "\n".join(lines) + "\n"

    def generate_notes(
        self,
        topology: ProjectTopology,
        folder_prefix: str,
    ) -> dict[str, str]:
        """Return dict of relative note paths to markdown contents."""
        clean_prefix = folder_prefix.strip().strip("/")
        return {
            f"{clean_prefix}/Overview.md": self.generate_overview(topology),
            f"{clean_prefix}/Decisions.md": self.generate_decisions(topology),
            f"{clean_prefix}/Findings.md": self.generate_findings(topology),
        }
