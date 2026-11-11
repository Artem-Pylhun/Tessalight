"""Single adapter factory shared by the HTTP routes and the background run worker."""

from __future__ import annotations

import os
import shutil

from app.agents.antigravity import AntigravityAgentAdapter
from app.agents.base import CodingAgentAdapter
from app.agents.claude_code import ClaudeCodeAdapter
from app.agents.hermes import HermesAgentAdapter
from app.agents.noop import NoopAgentAdapter
from app.config import Settings

ADAPTER_ALIASES: dict[str, str] = {
    "antigravity": "antigravity",
    "agy": "antigravity",
    "hermes": "hermes",
    "claude": "claude_code",
    "claude-code": "claude_code",
    "claude_code": "claude_code",
    "noop": "noop",
}


def canonical_adapter_name(name: str | None) -> str:
    return ADAPTER_ALIASES.get((name or "noop").strip().lower(), "noop")


def resolve_binary(binary: str) -> str:
    """Resolve a CLI name via PATH (finds .exe/.cmd shims on Windows); keep explicit paths as-is."""
    clean = (binary or "").strip()
    if not clean:
        return clean
    return shutil.which(clean) or clean


def binary_for_adapter(adapter_name: str, settings: Settings) -> str | None:
    canonical = canonical_adapter_name(adapter_name)
    if canonical == "antigravity":
        return settings.agy_bin
    if canonical == "hermes":
        return settings.hermes_bin
    if canonical == "claude_code":
        return settings.claude_bin
    return None


def hermes_mcp_flag() -> str | None:
    """Optional CLI flag for handing Hermes the per-run MCP config path.

    Hermes (`hermes chat --help`) has no such flag: MCP servers come from config.yaml
    `mcp_servers:` and the adapter exports per-run TESSELLA_* env for them. So the default
    is no flag; set TESSELLA_HERMES_MCP_FLAG to a flag name for a Hermes build that has one
    (the adapter strips it again if the binary rejects it). Empty string disables.
    """
    return (os.environ.get("TESSELLA_HERMES_MCP_FLAG") or "").strip() or None


def build_adapter(adapter_name: str, settings: Settings, run_id: int | None) -> CodingAgentAdapter:
    canonical = canonical_adapter_name(adapter_name)
    timeout = int(getattr(settings, "run_timeout_seconds", 600) or 600)
    if canonical == "antigravity":
        return AntigravityAgentAdapter(
            binary_path=resolve_binary(settings.agy_bin),
            model_name=settings.agy_model,
            effort=settings.agy_effort,
            vault_root=settings.vault_root,
            db_path=settings.db_path,
            run_id=run_id,
            timeout=timeout,
        )
    if canonical == "hermes":
        return HermesAgentAdapter(
            binary_path=resolve_binary(settings.hermes_bin),
            model_name=settings.llm_model,
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            vault_root=settings.vault_root,
            db_path=settings.db_path,
            run_id=run_id,
            mcp_config_flag=hermes_mcp_flag(),
        )
    if canonical == "claude_code":
        return ClaudeCodeAdapter(
            binary_path=resolve_binary(settings.claude_bin),
            model_name=settings.claude_model,
            vault_root=settings.vault_root,
            db_path=settings.db_path,
            run_id=run_id,
            timeout_seconds=timeout,
            max_budget_usd=settings.claude_max_budget_usd,
        )
    return NoopAgentAdapter()
