"""Unit and integration tests for Automated Dependency & Vulnerability Health Scanner."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.db import connect_db, init_db
from app.main import create_app
from app.models import WorkItemKind
from app.services.projects import ProjectService
from app.services.security_scanner import (
    SecurityScannerService,
    _parse_dotnet_vulnerabilities,
    _parse_npm_vulnerabilities,
    _parse_python_outdated,
    detect_ecosystem,
)
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


def test_detect_ecosystem_polyglot(tmp_path: Path) -> None:
    # 1. Unknown
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert detect_ecosystem(empty_dir) == "unknown"

    # 2. .NET
    dotnet_dir = tmp_path / "dotnet_app"
    dotnet_dir.mkdir()
    (dotnet_dir / "App.csproj").write_text("<Project></Project>", encoding="utf-8")
    assert detect_ecosystem(dotnet_dir) == "dotnet"

    # 3. Node.js
    npm_dir = tmp_path / "node_app"
    npm_dir.mkdir()
    (npm_dir / "package.json").write_text("{}", encoding="utf-8")
    assert detect_ecosystem(npm_dir) == "npm"

    # 4. Python
    py_dir = tmp_path / "py_app"
    py_dir.mkdir()
    (py_dir / "pyproject.toml").write_text("[project]", encoding="utf-8")
    assert detect_ecosystem(py_dir) == "python"

    # 5. Rust Cargo
    cargo_dir = tmp_path / "cargo_app"
    cargo_dir.mkdir()
    (cargo_dir / "Cargo.toml").write_text("[package]", encoding="utf-8")
    assert detect_ecosystem(cargo_dir) == "cargo"


def test_vulnerability_parsers() -> None:
    # 1. .NET output parsing
    sample_dotnet = """Project 'Alpha' has the following vulnerable packages
   [net8.0]:
   Top-level Package      Requested   Resolved   Severity   Advisory URL
   > System.Text.Json     7.0.0       7.0.0      High       https://github.com/advisories/GHSA-1234
   > Newtonsoft.Json      12.0.1      12.0.1     Moderate   https://github.com/advisories/GHSA-5678
"""
    dotnet_vulns = _parse_dotnet_vulnerabilities(sample_dotnet)
    assert len(dotnet_vulns) == 2
    assert dotnet_vulns[0]["package"] == "System.Text.Json"
    assert dotnet_vulns[0]["severity"] == "high"
    assert dotnet_vulns[1]["package"] == "Newtonsoft.Json"
    assert dotnet_vulns[1]["severity"] == "moderate"

    # 2. NPM JSON parsing
    sample_npm_json = json.dumps({
        "totalDependencies": 120,
        "vulnerabilities": {
            "lodash": {
                "name": "lodash",
                "severity": "high",
                "range": "<4.17.21",
                "nodes": ["node_modules/lodash"],
                "fixAvailable": {"name": "lodash", "version": "4.17.21", "isSemVerMajor": False},
            },
            "express": {
                "name": "express",
                "severity": "critical",
                "range": "<4.19.2",
                "nodes": ["node_modules/express"],
                "fixAvailable": True,
            },
        },
    })
    npm_vulns, total = _parse_npm_vulnerabilities(sample_npm_json)
    assert total == 120
    assert len(npm_vulns) == 2
    pkg_names = {v["package"] for v in npm_vulns}
    assert "lodash" in pkg_names
    assert "express" in pkg_names

    # 3. Python outdated parsing
    sample_pip = """Package    Version Latest Type
---------- ------- ------ -----
urllib3    1.26.5  2.2.1  wheel
requests   2.25.1  2.31.0 wheel
[notice] A new release of pip is available: 23.0.1 -> 24.0
"""
    py_vulns = _parse_python_outdated(sample_pip)
    assert len(py_vulns) == 2
    assert py_vulns[0]["package"] == "urllib3"
    assert py_vulns[0]["installed_version"] == "1.26.5"
    assert py_vulns[0]["patched_version"] == "2.2.1"


def test_security_scanner_service_mock_audit(tmp_path: Path) -> None:
    scanner = SecurityScannerService(timeout_sec=5)

    # Clean directory
    clean_dir = tmp_path / "clean_proj"
    clean_dir.mkdir()
    res = scanner.run_worktree_audit(101, clean_dir)
    assert res["clean"] is True
    assert res["ecosystem"] == "unknown"

    # Cached audit retrieval
    cached = SecurityScannerService.get_cached_audit(101)
    assert cached is not None
    assert cached["work_item_id"] == 101


def test_security_audit_api_and_pr_drawer(
    settings: Settings, temp_git_repo: Path
) -> None:
    app = create_app(settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")
    client.get("/")
    headers = {
        "Origin": f"http://127.0.0.1:{settings.port}",
        "Accept": "application/json",
    }

    # Register project & work item
    p_resp = client.post(
        "/projects",
        json={"name": "Audit Security Proj", "repo_path": "$CODE_ROOT/alpha-app", "focus": True},
        headers=headers,
    )
    proj_id = p_resp.json()["id"]

    wi_resp = client.post(
        "/work-items",
        json={"project_id": proj_id, "title": "Security Check Work Item", "kind": "feature"},
        headers=headers,
    )
    wi_id = wi_resp.json()["id"]

    # Ensure worktree
    wt_resp = client.post(f"/work-items/{wi_id}/worktree", headers=headers)
    assert wt_resp.status_code in (200, 201)

    # POST /work-items/{id}/audit-dependencies (JSON)
    audit_resp = client.post(f"/work-items/{wi_id}/audit-dependencies", headers=headers)
    assert audit_resp.status_code == 200
    data = audit_resp.json()
    assert "clean" in data
    assert "ecosystem" in data

    # POST /work-items/{id}/audit-dependencies (HTMX returns work_item_diff.html)
    htmx_headers = {
        "Origin": f"http://127.0.0.1:{settings.port}",
        "HX-Request": "true",
    }
    htmx_resp = client.post(f"/work-items/{wi_id}/audit-dependencies", headers=htmx_headers)
    assert htmx_resp.status_code == 200
    assert "Audit Dependencies" in htmx_resp.text
    if data["clean"]:
        assert "Dependencies Secure" in htmx_resp.text
