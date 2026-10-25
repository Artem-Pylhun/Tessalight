"""Read-only, path-jailed Obsidian Markdown reader and relative path validator."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

from app.security import redact_secrets
from app.services import NotFoundError, SecurityViolationError

BLOCKED_VAULT_DIRS = frozenset({".obsidian", ".git", ".trash"})


@dataclass(frozen=True, slots=True)
class ObsidianNoteSnapshot:
    rel_path: str
    title: str
    category: str
    content: str
    preview: str
    sha256: str


@dataclass(frozen=True, slots=True)
class ObsidianBriefingSnapshot:
    configured: bool
    vault_root: str = ""
    project_folder: str = ""
    notes: list[ObsidianNoteSnapshot] = field(default_factory=list)
    notice: str | None = None


def _check_parts_for_blocked_segments(parts: tuple[str, ...], raw_label: str) -> None:
    for part in parts:
        if not part:
            raise SecurityViolationError(
                f"Empty path segment is forbidden in {raw_label!r}."
            )
        lower = part.lower()
        if lower in BLOCKED_VAULT_DIRS:
            raise SecurityViolationError(
                f"Blocked access to protected directory {part!r} in {raw_label!r}."
            )
        if part in (".", ".."):
            raise SecurityViolationError(
                f"Path traversal segment {part!r} is forbidden in {raw_label!r}."
            )
        if part.startswith("."):
            raise SecurityViolationError(
                f"Dotfile/dot-directory access is forbidden: {part!r} in {raw_label!r}."
            )


def validate_relative_markdown_path(rel_path: str | Path) -> str:
    """Validate a vault-relative Markdown path across both Windows and POSIX conventions."""
    raw_str = str(rel_path).strip()
    if not raw_str:
        raise SecurityViolationError("Obsidian note path cannot be empty.")

    if (
        raw_str.startswith(("/", "\\"))
        or ":" in raw_str
        or PurePosixPath(raw_str).is_absolute()
        or PureWindowsPath(raw_str).is_absolute()
    ):
        raise SecurityViolationError(
            f"Obsidian note path must be relative to vault root (got {raw_str!r})."
        )

    normalized = raw_str.replace("\\", "/")
    if "//" in normalized or normalized.endswith("/"):
        raise SecurityViolationError(f"Malformed Obsidian note path: {raw_str!r}")

    parts = tuple(normalized.split("/"))
    _check_parts_for_blocked_segments(parts, raw_str)

    pure = PurePosixPath(normalized)
    if pure.suffix.lower() != ".md" or not pure.stem:
        raise SecurityViolationError(
            f"Only Markdown (.md) notes may be accessed in Obsidian: {raw_str!r}"
        )
    return pure.as_posix()


class ObsidianBriefingReader:
    """Strictly read-only Markdown reader confined to vault_root."""

    def __init__(self, vault_root: Path) -> None:
        self._vault_root = vault_root.expanduser().resolve()

    @property
    def vault_root(self) -> Path:
        return self._vault_root

    def resolve_safe_dir(self, rel_dir: str | Path) -> Path:
        """Resolve a directory inside the vault, rejecting escapes and hidden dirs."""
        raw_str = str(rel_dir).strip()
        if not raw_str:
            return self._vault_root

        candidate_pure = PurePath(raw_str)
        if candidate_pure.is_absolute():
            candidate = Path(raw_str).resolve()
        else:
            normalized = raw_str.replace("\\", "/").strip("/")
            if normalized:
                _check_parts_for_blocked_segments(tuple(normalized.split("/")), raw_str)
            candidate = (self._vault_root / raw_str).resolve()

        if not candidate.is_relative_to(self._vault_root):
            raise SecurityViolationError(
                f"Obsidian path {raw_str!r} escapes vault root {self._vault_root}."
            )

        rel_resolved = candidate.relative_to(self._vault_root)
        if rel_resolved.parts:
            _check_parts_for_blocked_segments(rel_resolved.parts, raw_str)
        return candidate

    def resolve_safe_markdown_path(self, rel_path: str | Path) -> Path:
        """Resolve and validate a Markdown note path inside vault_root."""
        clean_rel = validate_relative_markdown_path(rel_path)

        resolved = (self._vault_root / clean_rel).resolve()
        if not resolved.is_relative_to(self._vault_root):
            raise SecurityViolationError(
                f"Resolved Obsidian note {rel_path!r} escapes vault root."
            )

        rel_after_resolve = resolved.relative_to(self._vault_root)
        _check_parts_for_blocked_segments(rel_after_resolve.parts, str(rel_path))
        if resolved.suffix.lower() != ".md":
            raise SecurityViolationError(
                f"Resolved Obsidian target is not a Markdown (.md) file: {rel_path!r}"
            )
        return resolved

    def read_note(
        self,
        rel_path: str | Path,
        *,
        category: str = "general",
    ) -> ObsidianNoteSnapshot:
        """Read a single path-jailed Markdown note in read-only mode."""
        resolved = self.resolve_safe_markdown_path(rel_path)
        if not resolved.exists() or not resolved.is_file():
            raise NotFoundError(f"Obsidian note not found: {rel_path!r}")

        raw_bytes = resolved.read_bytes()
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        safe_text, _ = redact_secrets(raw_text)

        lines = [ln.strip() for ln in safe_text.splitlines() if ln.strip()]
        title = resolved.stem
        body_lines = lines
        if lines and lines[0].startswith("#"):
            title = lines[0].lstrip("#").strip() or resolved.stem
            body_lines = lines[1:]

        preview = " ".join(body_lines)[:180] if body_lines else title
        rel_posix = resolved.relative_to(self._vault_root).as_posix()

        return ObsidianNoteSnapshot(
            rel_path=rel_posix,
            title=title,
            category=category,
            content=safe_text,
            preview=preview,
            sha256=sha256,
        )

    def read_project_context(
        self,
        project_obsidian_path: str,
        *,
        max_notes: int = 8,
    ) -> ObsidianBriefingSnapshot:
        """Read Overview, Decisions, Findings, and latest Handoff notes for a project."""
        if not self._vault_root.exists():
            return ObsidianBriefingSnapshot(
                configured=True,
                vault_root=str(self._vault_root),
                notice="Configured VAULT_ROOT directory does not exist.",
            )

        target_dir = self.resolve_safe_dir(project_obsidian_path)
        rel_folder = (
            target_dir.relative_to(self._vault_root).as_posix()
            if target_dir != self._vault_root
            else ""
        )
        if not target_dir.exists() or not target_dir.is_dir():
            return ObsidianBriefingSnapshot(
                configured=True,
                vault_root=str(self._vault_root),
                project_folder=rel_folder,
                notice=f"Project Obsidian folder '{rel_folder}' not found in vault.",
            )

        collected: list[ObsidianNoteSnapshot] = []
        seen_paths: set[str] = set()

        def _try_add(file_path: Path, category: str) -> None:
            if len(collected) >= max_notes:
                return
            try:
                resolved = file_path.resolve()
                if not resolved.is_relative_to(self._vault_root):
                    return
                rel = resolved.relative_to(self._vault_root).as_posix()
                if rel in seen_paths:
                    return
                snap = self.read_note(rel, category=category)
            except (SecurityViolationError, NotFoundError, OSError):
                return
            seen_paths.add(snap.rel_path)
            collected.append(snap)

        canonical_files = (
            ("Overview.md", "overview"),
            ("overview.md", "overview"),
            ("Decisions.md", "decision"),
            ("decisions.md", "decision"),
            ("Findings.md", "finding"),
            ("findings.md", "finding"),
            ("Handoff.md", "handoff"),
        )
        for filename, category in canonical_files:
            candidate = target_dir / filename
            if candidate.exists():
                _try_add(candidate, category)

        subfolders = (
            ("Handoffs", "handoff"),
            ("Decisions", "decision"),
            ("Findings", "finding"),
        )
        for folder_name, category in subfolders:
            sub = target_dir / folder_name
            if sub.exists() and sub.is_dir() and not sub.name.startswith("."):
                md_files = sorted(
                    (p for p in sub.iterdir() if p.suffix.lower() == ".md" and not p.name.startswith(".")),
                    key=lambda p: p.name,
                    reverse=True,
                )
                for md in md_files[:2]:
                    _try_add(md, category)

        return ObsidianBriefingSnapshot(
            configured=True,
            vault_root=str(self._vault_root),
            project_folder=rel_folder,
            notes=collected,
            notice=None if collected else "No Markdown notes found in project folder.",
        )
