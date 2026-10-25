"""Deterministic, path-jailed, SHA-256 concurrency-guarded atomic Obsidian vault writer."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import uuid

from app.services import ConflictError, SecurityViolationError
from app.services.obsidian import (
    _check_parts_for_blocked_segments,
    validate_relative_markdown_path,
)


class ObsidianVaultWriter:
    """Strictly path-jailed writer for approved Obsidian Markdown notes."""

    def __init__(self, vault_root: Path) -> None:
        self._vault_root = vault_root.expanduser().resolve()

    @property
    def vault_root(self) -> Path:
        return self._vault_root

    def _validate_and_resolve_target(self, rel_path: str | Path) -> tuple[Path, str]:
        clean_rel = validate_relative_markdown_path(rel_path)
        resolved_vault = self._vault_root.resolve()

        target = (resolved_vault / clean_rel).resolve()
        if not target.is_relative_to(resolved_vault):
            raise SecurityViolationError(
                f"Resolved target note {clean_rel!r} escapes vault root."
            )

        # Inspect all ancestor directory components from vault root to target parent
        pure = PurePosixPath(clean_rel)
        current = resolved_vault
        for part in pure.parts[:-1]:
            current = current / part
            if current.exists():
                res = current.resolve()
                if not res.is_relative_to(resolved_vault):
                    raise SecurityViolationError(
                        f"Directory segment {part!r} in path {clean_rel!r} escapes vault root via symlink: {res}"
                    )
                if current.is_symlink():
                    link_target = Path(os.readlink(current))
                    if not link_target.is_absolute():
                        link_target = (current.parent / link_target).resolve()
                    else:
                        link_target = link_target.resolve()
                    if not link_target.is_relative_to(resolved_vault):
                        raise SecurityViolationError(
                            f"Symlink directory {current.name!r} in {clean_rel!r} points outside vault root."
                        )

        if target.exists() and target.is_symlink():
            if not target.resolve().is_relative_to(resolved_vault):
                raise SecurityViolationError(
                    f"Target file {clean_rel!r} is a symlink escaping vault root."
                )

        rel_after_resolve = target.relative_to(resolved_vault)
        _check_parts_for_blocked_segments(rel_after_resolve.parts, clean_rel)
        if target.suffix.lower() != ".md":
            raise SecurityViolationError(
                f"Resolved target note {clean_rel!r} is not a Markdown (.md) file."
            )

        return target, clean_rel

    def write_note(
        self,
        rel_path: str | Path,
        content: str,
        *,
        expected_sha256: str | None = None,
    ) -> tuple[Path, str]:
        """Atomically write content to a Markdown note, enforcing path-jail and SHA-256 checks."""
        target, clean_rel = self._validate_and_resolve_target(rel_path)

        if expected_sha256 is not None:
            clean_expected = expected_sha256.strip().lower()
            if not clean_expected:
                # Expected new file: target must NOT already exist
                if target.exists():
                    raise ConflictError(
                        f"Cannot create note {clean_rel!r}: file already exists concurrently on disk."
                    )
            else:
                # Expected existing file with matching SHA-256
                if not target.exists() or not target.is_file():
                    raise ConflictError(
                        f"Cannot update note {clean_rel!r}: target file does not exist on disk (expected SHA-256 {clean_expected[:8]}...)."
                    )
                current_sha = hashlib.sha256(target.read_bytes()).hexdigest().lower()
                if current_sha != clean_expected:
                    raise ConflictError(
                        f"Concurrent modification conflict on note {clean_rel!r}: "
                        f"expected SHA-256 {clean_expected[:8]}..., but current on-disk SHA-256 is {current_sha[:8]}..."
                    )

        target.parent.mkdir(parents=True, exist_ok=True)
        encoded = content.encode("utf-8")
        actual_sha256 = hashlib.sha256(encoded).hexdigest()

        # Atomic sibling write
        temp_file = target.parent / f".{target.stem}_{uuid.uuid4().hex}.tmp"
        try:
            with open(temp_file, "wb") as f:
                f.write(encoded)
                f.flush()
                os.fsync(f.fileno())
            temp_file.replace(target)
        finally:
            if temp_file.exists():
                try:
                    temp_file.unlink()
                except OSError:
                    pass

        return target, actual_sha256

    def append_note(
        self,
        rel_path: str | Path,
        content_to_append: str,
        *,
        expected_sha256: str | None = None,
    ) -> tuple[Path, str]:
        """Atomically append content to an existing note, or create if non-existent."""
        target, clean_rel = self._validate_and_resolve_target(rel_path)

        existing_text = ""
        if target.exists() and target.is_file():
            raw_bytes = target.read_bytes()
            current_sha = hashlib.sha256(raw_bytes).hexdigest().lower()
            if expected_sha256 is not None and expected_sha256.strip():
                clean_expected = expected_sha256.strip().lower()
                if current_sha != clean_expected:
                    raise ConflictError(
                        f"Concurrent modification conflict on note {clean_rel!r}: "
                        f"expected SHA-256 {clean_expected[:8]}..., but current on-disk SHA-256 is {current_sha[:8]}..."
                    )
            existing_text = raw_bytes.decode("utf-8", errors="replace")
        elif expected_sha256 is not None and expected_sha256.strip():
            clean_expected = expected_sha256.strip().lower()
            raise ConflictError(
                f"Cannot append to note {clean_rel!r}: target file does not exist on disk (expected SHA-256 {clean_expected[:8]}...)."
            )

        append_text = content_to_append.strip()
        if existing_text.strip():
            combined = f"{existing_text.rstrip()}\n\n{append_text}\n"
        else:
            combined = f"{append_text}\n"

        target.parent.mkdir(parents=True, exist_ok=True)
        encoded = combined.encode("utf-8")
        actual_sha256 = hashlib.sha256(encoded).hexdigest()

        temp_file = target.parent / f".{target.stem}_{uuid.uuid4().hex}.tmp"
        try:
            with open(temp_file, "wb") as f:
                f.write(encoded)
                f.flush()
                os.fsync(f.fileno())
            temp_file.replace(target)
        finally:
            if temp_file.exists():
                try:
                    temp_file.unlink()
                except OSError:
                    pass

        return target, actual_sha256
