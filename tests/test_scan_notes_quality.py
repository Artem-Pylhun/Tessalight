"""Scanner note quality: only detected facts, no empty sections, minimal repos get Overview only."""

from __future__ import annotations

import json
from pathlib import Path
import re

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.services.scanner import ObsidianNoteGenerator, UniversalScanEngine

JSON = {"Accept": "application/json"}
_HEADING = re.compile(r"^(#{1,6}) ", re.MULTILINE)


def _notes(repo: Path, name: str = "Demo") -> dict[str, str]:
    topology = UniversalScanEngine().scan(repo, name)
    return ObsidianNoteGenerator().generate_notes(topology, "Projects/Demo")


def _assert_no_empty_headings(body: str) -> None:
    """A heading is empty when only blank lines separate it from a same-or-higher-level heading or EOF."""
    matches = list(_HEADING.finditer(body))
    for idx, m in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        nl = body.find(chr(10), m.start())
        line_end = len(body) if nl == -1 else nl + 1
        content = body[line_end:end].strip()
        if not content:
            nxt = matches[idx + 1] if idx + 1 < len(matches) else None
            assert nxt is not None and len(nxt.group(1)) > len(m.group(1)), body


def test_readme_only_repo_proposes_only_overview(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# Demo\n\nA tiny demo project.\n", encoding="utf-8")
    notes = _notes(tmp_path)

    assert list(notes) == ["Projects/Demo/Overview.md"]
    body = notes["Projects/Demo/Overview.md"]
    assert "A tiny demo project." in body
    assert "Unknown (no manifest files detected)" in body
    assert "`README.md`" in body
    assert "**Files**: 1" in body
    assert "Little to scan yet — re-run Scan repo after adding code." in body
    for forbidden in ("Polyglot", "Local-First", "Generic Repository", "(generic)", "below", "API keys", "shell=False"):
        assert forbidden not in body
    assert "| Component" not in body
    _assert_no_empty_headings(body)


def test_python_fastapi_repo_has_detected_decisions_and_no_tessella_principles(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "svc"\ndependencies = ["fastapi", "pytest"]\n\n[tool.ruff]\nline-length = 100\n',
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("# TODO: add more\n", encoding="utf-8")
    notes = _notes(tmp_path)

    assert set(notes) == {
        "Projects/Demo/Overview.md",
        "Projects/Demo/Decisions.md",
        "Projects/Demo/Findings.md",
    }
    overview = notes["Projects/Demo/Overview.md"]
    decisions = notes["Projects/Demo/Decisions.md"]
    findings = notes["Projects/Demo/Findings.md"]
    assert "FastAPI" in overview
    assert "Python" in overview
    assert "Little to scan yet" not in overview
    assert "FastAPI" in decisions
    assert "Ruff" in decisions
    assert "`pytest`" in findings
    assert "`TODO` comments: 1" in findings
    for body in notes.values():
        for forbidden in ("Local-First", "Cost-Free", "Safe Subprocess", "Polyglot", "No `.env.example` required"):
            assert forbidden not in body
        _assert_no_empty_headings(body)


def test_env_example_lists_names_not_values(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "web", "dependencies": {"next": "14.0.0"}}), encoding="utf-8"
    )
    (tmp_path / ".env.example").write_text("DATABASE_URL=postgres://u:hunter2pw@db/x\nAPI_TOKEN=abc123xyz\n", encoding="utf-8")
    findings = _notes(tmp_path)["Projects/Demo/Findings.md"]

    assert "`DATABASE_URL`" in findings
    assert "`API_TOKEN`" in findings
    assert "hunter2pw" not in findings
    assert "abc123xyz" not in findings
    _assert_no_empty_headings(findings)


def test_env_example_alone_produces_findings_without_decisions(tmp_path: Path) -> None:
    (tmp_path / ".env.example").write_text("FOO=bar\n", encoding="utf-8")
    notes = _notes(tmp_path)
    assert "Projects/Demo/Findings.md" in notes
    assert "Projects/Demo/Decisions.md" not in notes
    assert "`FOO`" in notes["Projects/Demo/Findings.md"]


def test_missing_tests_reported_as_not_detected(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\ndependencies = []\n', encoding="utf-8")
    findings = _notes(tmp_path)["Projects/Demo/Findings.md"]
    assert "Not detected" in findings
    assert "pytest" not in findings


def test_empty_repo_scan_route_proposes_single_overview(settings: Settings) -> None:
    client = TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")
    client.get("/")
    origin = {"Origin": f"http://127.0.0.1:{settings.port}"}
    client.post("/projects", data={"name": "Tiny", "repo_path": "$CODE_ROOT/tiny"}, headers=origin, follow_redirects=False)
    pid = client.get("/projects", headers=JSON).json()[0]["id"]
    resp = client.post(f"/projects/{pid}/scan", data={}, headers=origin, follow_redirects=False)
    assert resp.status_code in (200, 303)

    approvals = client.get(f"/approvals?project_id={pid}", headers=JSON).json()
    rels = [json.loads(a["payload_json"])["rel_path"] for a in approvals if a["proposal_type"] == "write_obsidian_note"]
    assert len(rels) == 1 and rels[0].endswith("Overview.md")
