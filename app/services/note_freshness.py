"""Helpers shared by documentation proposals and the context packer: frontmatter and scan freshness.

Everything here is deterministic and read-only. The latest-scan lookup is cached in-process per
``(directory, HEAD sha, working-tree status hash)`` so repeated context packs stay cheap.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import time

from app.services.git_info import run_git

SCAN_SOURCE = "tessella-scan"
GENERATED_SOURCE = "tessella-generated"
SCAN_NOTE_NAMES = ("Overview.md", "Decisions.md", "Findings.md")
# Headings the scanner emits (older boilerplate too) - such files count as machine-generated.
SCANNER_HEADING_RE = re.compile(
    r"^#\s+.*(Project Overview|Architectural Decisions|Findings\s*(?:&|and)\s*Prerequisites|Guidelines\s*&\s*Roadmap)",
    re.IGNORECASE,
)
STUB_RE = re.compile(r"No (?:decisions|findings) detected by the latest scan", re.IGNORECASE)
_FM_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)

_SCAN_CACHE: dict[tuple[str, str, str], dict[str, str]] = {}
_SCAN_CACHE_MAX = 32
_NON_GIT_TTL_SECONDS = 60


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Return ``(flat key/value frontmatter, body without frontmatter)``; tolerant of no frontmatter."""
    m = _FM_RE.match(text or "")
    if not m:
        return {}, text or ""
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() and not key.startswith((" ", "\t")):
            meta[key.strip().lower()] = value.strip().strip("\"'")
    return meta, text[m.end():]


def normalize_body(text: str) -> str:
    """Body used for equality checks: no frontmatter, LF endings, no trailing whitespace."""
    _, body = parse_frontmatter(text)
    lines = [ln.rstrip() for ln in body.replace("\r\n", "\n").split("\n")]
    return "\n".join(lines).strip()


def with_frontmatter(body: str, **fields: str) -> str:
    head = "\n".join(f"{k}: {v}" for k, v in fields.items())
    return f"---\n{head}\n---\n\n{body.lstrip()}"


def is_machine_generated(text: str) -> bool:
    """True when a vault note was produced by Tessella (frontmatter source, scanner heading or stub)."""
    meta, body = parse_frontmatter(text)
    if meta.get("source") in (SCAN_SOURCE, GENERATED_SOURCE):
        return True
    first = next((ln for ln in body.splitlines() if ln.strip()), "")
    return bool(SCANNER_HEADING_RE.match(first)) or bool(STUB_RE.search(body))


def is_stub(text: str) -> bool:
    return bool(STUB_RE.search(normalize_body(text)))


def _tree_key(directory: Path) -> tuple[str, str, str]:
    head = run_git(directory, ["rev-parse", "HEAD"])
    if head.returncode != 0:
        return str(directory), "nogit", str(int(time.time() // _NON_GIT_TTL_SECONDS))
    status = run_git(directory, ["status", "--porcelain"])
    digest = hashlib.sha256((status.stdout if status.returncode == 0 else "").encode("utf-8", "replace"))
    return str(directory), head.stdout.strip(), digest.hexdigest()[:16]


def latest_scan_notes(directory: Path, project_name: str, display_repo_path: str) -> dict[str, str]:
    """Scanner output for ``directory`` as ``{"Overview.md": body, ...}`` (no frontmatter).

    ``display_repo_path`` replaces the scanned path in the notes so a worktree scan matches the
    primary-checkout scan (and the notes already in the vault).
    """
    from dataclasses import replace

    from app.services.scanner import ObsidianNoteGenerator, UniversalScanEngine

    directory = directory.resolve()
    key = _tree_key(directory)
    cached = _SCAN_CACHE.get(key)
    if cached is not None:
        return dict(cached)
    topology = UniversalScanEngine().scan(directory, project_name)
    topology = replace(topology, repo_path=display_repo_path)
    notes = ObsidianNoteGenerator().generate_notes(topology, "_")
    result = {Path(rel).name: body for rel, body in notes.items()}
    if len(_SCAN_CACHE) >= _SCAN_CACHE_MAX:
        _SCAN_CACHE.clear()
    _SCAN_CACHE[key] = result
    return dict(result)
