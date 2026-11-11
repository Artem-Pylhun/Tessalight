"""Hermes MCP wiring: per-run TESSELLA_* env + config.yaml template (Hermes has no per-run MCP flag)."""

from __future__ import annotations

import json
from pathlib import Path

from app.agents.base import AgentRunRequest
from app.agents.factory import build_adapter, hermes_mcp_flag
from app.agents.hermes import HermesAgentAdapter, hermes_mcp_servers_template
from app.config import Settings
from app.models import ExecutionMode, WorkflowType


def _mock_hermes(tmp_path: Path) -> tuple[Path, Path]:
    dump = tmp_path / "dump.json"
    script = tmp_path / "mock_hermes.py"
    script.write_text(
        "import json, os, sys\n"
        f"cfg = os.environ.get('TESSELLA_MCP_CONFIG_PATH')\n"
        "dump = {'argv': sys.argv[1:], 'env': {k: v for k, v in os.environ.items() if k.startswith('TESSELLA_')},\n"
        "        'config': json.load(open(cfg)) if cfg and os.path.exists(cfg) else None}\n"
        f"json.dump(dump, open({str(dump)!r}, 'w'))\n"
        "print(json.dumps({'type': 'result', 'text': 'ok', 'session_id': 's1'}))\n",
        encoding="utf-8",
    )
    return script, dump


def _request() -> AgentRunRequest:
    return AgentRunRequest(
        project_id=7,
        workflow_type=WorkflowType.PLAN,
        execution_mode=ExecutionMode.READ_ONLY,
        prompt_text="p",
        work_item_id=3,
    )


def test_adapter_exports_per_run_env_and_config_lists_both_servers(tmp_path: Path) -> None:
    script, dump = _mock_hermes(tmp_path)
    vault = tmp_path / "vault"
    vault.mkdir()
    HermesAgentAdapter(
        binary_path=str(script), vault_root=vault, db_path=tmp_path / "t.db", run_id=11, timeout_seconds=20
    ).execute(_request())
    rec = json.loads(dump.read_text(encoding="utf-8"))
    assert rec["env"]["TESSELLA_PROJECT_ID"] == "7"
    assert rec["env"]["TESSELLA_WORK_ITEM_ID"] == "3"
    assert rec["env"]["TESSELLA_RUN_ID"] == "11"
    assert rec["env"]["TESSELLA_VAULT_ROOT"] == str(vault.resolve())
    servers = rec["config"]["mcpServers"]
    assert set(servers) == {"obsidian", "companion"}
    assert "app.mcp.obsidian_server" in servers["obsidian"]["args"]
    assert "app.mcp.companion_server" in servers["companion"]["args"]
    assert "--mcp-config" not in rec["argv"]


def test_factory_flag_env_override(monkeypatch, tmp_path: Path, settings: Settings) -> None:
    monkeypatch.delenv("TESSELLA_HERMES_MCP_FLAG", raising=False)
    assert hermes_mcp_flag() is None
    monkeypatch.setenv("TESSELLA_HERMES_MCP_FLAG", "")
    assert hermes_mcp_flag() is None
    monkeypatch.setenv("TESSELLA_HERMES_MCP_FLAG", "--mcp-config")
    assert hermes_mcp_flag() == "--mcp-config"

    script, dump = _mock_hermes(tmp_path)
    s = Settings(
        data_dir=settings.data_dir, db_path=settings.db_path, worktrees_dir=settings.worktrees_dir,
        code_root=settings.code_root, vault_root=settings.vault_root, host="127.0.0.1", port=8780,
        hermes_bin=str(script),
    )
    adapter = build_adapter("hermes", s, 5)
    adapter.execute(_request())
    argv = json.loads(dump.read_text(encoding="utf-8"))["argv"]
    i = argv.index("--mcp-config")
    assert argv[i + 1].endswith(".json")


def test_config_yaml_template_obsidian_readonly_companion_proposal_only() -> None:
    tpl = hermes_mcp_servers_template()
    assert set(tpl) == {"obsidian", "companion"}
    assert "${TESSELLA_VAULT_ROOT}" in tpl["obsidian"]["args"]
    assert tpl["companion"]["env"]["TESSELLA_RUN_ID"] == "${TESSELLA_RUN_ID}"
    assert tpl["companion"]["env"]["TESSELLA_RUN_TOKEN"] == "${TESSELLA_RUN_TOKEN}"
