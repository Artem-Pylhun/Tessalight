"""Stage 11 tests: Full MVP v0.1 regression sweep verifying all 8 core safety invariants."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import uuid

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.main import create_app
from app.models import ApprovalStatus, ProposalType, TaskStatus
from app.security import (
    SESSION_COOKIE_NAME,
    redact_secrets,
    sanitize_payload,
)
from app.services import ConflictError, SecurityViolationError, ValidationError
from app.services.approvals import ApprovalService
from app.services.git_info import assert_safe_git_args, validate_git_ref
from app.services.obsidian import ObsidianBriefingReader, validate_relative_markdown_path
from app.services.obsidian_writer import ObsidianVaultWriter
from app.services.projects import ProjectService
from scripts.check_quality import check_python_ast, check_templates_no_external_cdns


def test_regression_subprocess_shell_false_and_no_external_cdns() -> None:
    """Invariant 1: Zero unsafe shell execution and zero external network/CDN dependencies."""
    ast_errors = check_python_ast()
    assert ast_errors == [], f"AST safety violations found: {ast_errors}"

    template_errors = check_templates_no_external_cdns()
    assert template_errors == [], f"Template CDN violations found: {template_errors}"


def test_regression_git_command_denylist_enforcement() -> None:
    """Invariant 2: Tessella never automatically merges, rebases, pushes, or destructively modifies branches."""
    # Forbidden subcommands
    for subcmd in ("merge", "rebase", "push"):
        with pytest.raises(SecurityViolationError, match="Forbidden Git subcommand"):
            assert_safe_git_args(["git", subcmd, "origin", "main"])
        with pytest.raises(SecurityViolationError, match="Forbidden Git subcommand"):
            assert_safe_git_args(["git", "-C", "/tmp", subcmd])

    # Destructive branch deletion
    for flag in ("-d", "-D", "--delete", "-dfoo"):
        with pytest.raises(SecurityViolationError, match="Forbidden destructive Git branch deletion"):
            assert_safe_git_args(["git", "branch", flag, "feature-branch"])

    # Destructive reset --hard
    with pytest.raises(SecurityViolationError, match="Forbidden destructive 'git reset --hard'"):
        assert_safe_git_args(["git", "reset", "--hard", "HEAD~1"])

    # Destructive clean -f
    for flag in ("-f", "--force", "-fd"):
        with pytest.raises(SecurityViolationError, match="Forbidden destructive 'git clean -f'"):
            assert_safe_git_args(["git", "clean", flag])

    # Git ref validation against option injection and path traversal
    for bad_ref in ("--option", "-flag", "head..tail", "wi@{1}", "branch.lock", "refs//heads/"):
        with pytest.raises((ValidationError, SecurityViolationError)):
            validate_git_ref(bad_ref)


def test_regression_obsidian_jail_security(temp_obsidian_vault: Path, tmp_path: Path) -> None:
    """Invariant 3: Vault paths are strictly relative, jailed, markdown-only, and block protected directories."""
    reader = ObsidianBriefingReader(temp_obsidian_vault)

    # Relative path validator
    for bad in (
        "",
        "/absolute/path.md",
        "\\windows\\path.md",
        "C:/Windows/path.md",
        "C:\\Windows\\path.md",
        "../traversal.md",
        "nested/../../escape.md",
        ".obsidian/workspace.json",
        ".git/config.md",
        ".trash/deleted.md",
        ".secret.md",
        "Projects/.hidden/note.md",
        "document.txt",
        "document.pdf",
    ):
        with pytest.raises(SecurityViolationError):
            validate_relative_markdown_path(bad)
        with pytest.raises(SecurityViolationError):
            reader.resolve_safe_markdown_path(bad)

    # Symlink escape target detection
    outside = tmp_path / "outside.md"
    outside.write_text("# Escaped", encoding="utf-8")
    symlink_note = temp_obsidian_vault / "Projects" / "Alpha" / "sym_escape.md"
    try:
        os.symlink(outside, symlink_note)
    except OSError:
        pass
    else:
        with pytest.raises(SecurityViolationError):
            reader.read_note("Projects/Alpha/sym_escape.md")


def test_regression_sha256_concurrency_locking(temp_obsidian_vault: Path) -> None:
    """Invariant 4: Concurrent modifications produce SHA-256 optimistic conflict errors."""
    writer = ObsidianVaultWriter(temp_obsidian_vault)
    rel = "Projects/Alpha/Concurrent.md"

    # 1. Create file initially
    _, sha1 = writer.write_note(rel, "# Version 1\n", expected_sha256="")
    assert sha1

    # 2. Duplicate create fails (file now exists)
    with pytest.raises(ConflictError, match="already exists"):
        writer.write_note(rel, "# Duplicate\n", expected_sha256="")

    # 3. Update with wrong expected_sha256 fails
    with pytest.raises(ConflictError, match="Concurrent modification conflict"):
        writer.write_note(rel, "# Stale Update\n", expected_sha256="00000000000000000000000000000000")

    # 4. Update with matching expected_sha256 succeeds
    _, sha2 = writer.write_note(rel, "# Version 2\n", expected_sha256=sha1)
    assert sha2 != sha1

    # 5. Concurrent append with outdated hash fails
    with pytest.raises(ConflictError, match="Concurrent modification conflict"):
        writer.append_note(rel, "Extra lines", expected_sha256=sha1)

    # 6. Append with valid expected hash succeeds
    _, sha3 = writer.append_note(rel, "Extra lines", expected_sha256=sha2)
    assert sha3 != sha2


def test_regression_single_execution_approvals(db_conn: sqlite3.Connection, temp_obsidian_vault: Path) -> None:
    """Invariant 5: Approvals transition atomically and can never be executed or decided twice."""
    settings = Settings(
        data_dir=temp_obsidian_vault,
        db_path=temp_obsidian_vault / "d.db",
        worktrees_dir=temp_obsidian_vault / "w",
        code_root=temp_obsidian_vault,
        vault_root=temp_obsidian_vault,
    )
    proj = ProjectService(db_conn, settings).register_project(
        name="RegrProj", repo_path="$CODE_ROOT/regr"
    )
    approvals = ApprovalService(db_conn, vault_root=temp_obsidian_vault)

    ap = approvals.propose(
        project_id=proj.id,
        proposal_type=ProposalType.CREATE_TASK,
        payload={"title": "Single Execution Task"},
    )
    assert ap.status == ApprovalStatus.PENDING

    # First approve succeeds
    app1 = approvals.approve(ap.id, reviewer_note="First decision")
    assert app1.status == ApprovalStatus.APPROVED
    assert app1.executed_at is not None

    # Second approve fails with ConflictError
    with pytest.raises(ConflictError, match="cannot be executed twice"):
        approvals.approve(ap.id)

    # Rejecting an already approved item fails
    with pytest.raises(ConflictError, match="cannot be decided again"):
        approvals.reject(ap.id)


def test_regression_secret_redaction_sweep() -> None:
    """Invariant 6: High-entropy secrets and credentials are scrubbed before storage."""
    raw_blob = (
        "AWS_ACCESS_KEY_ID: AKIAIOSFODNN7EXAMPLE\n"
        "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY\n"
        "GOOGLE_KEY=AIzaSyD-9876543210abcdefghijklmnopqrstuvw\n"
        "db_uri=postgres://admin:s3cr3tPassword!@internal-db:5432/prod\n"
        "redis_uri=redis://default:topSecretRedisPass@10.0.0.1:6379/0\n"
        "jwt=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U\n"
    )
    redacted, was_redacted = redact_secrets(raw_blob)
    assert was_redacted is True
    for leaked in (
        "AKIAIOSFODNN7EXAMPLE",
        "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "AIzaSyD-9876543210abcdefghijklmnopqrstuvw",
        "s3cr3tPassword!",
        "topSecretRedisPass",
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    ):
        assert leaked not in redacted


def test_regression_payload_size_capping() -> None:
    """Invariant 7: Payload size caps are strictly enforced even under edge-case expansions."""
    cap = 512
    huge_data = {"text": "A" * 2000, "meta": {"nested": "B" * 2000}}
    json_out, _, truncated = sanitize_payload(huge_data, max_bytes=cap)
    assert truncated is True
    assert len(json_out.encode("utf-8")) <= cap
    parsed = json.loads(json_out)
    assert parsed["_truncated"] is True


def test_regression_localhost_security_hardening(settings: Settings) -> None:
    """Invariant 8: Non-loopback Host, cross-origin Origin, and missing SameSite=Strict cookies are blocked."""
    app = create_app(settings)
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.port}")

    # 1. Invalid Host header blocked even on GET
    bad_host = client.get("/", headers={"Host": "attacker.example.com"})
    assert bad_host.status_code == 403

    # 2. Valid GET sets HttpOnly + SameSite=strict session cookie
    good_get = client.get("/")
    assert good_get.status_code == 200
    set_cookie = good_get.headers.get("set-cookie", "")
    assert SESSION_COOKIE_NAME in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "samesite=strict" in set_cookie.lower()

    # 3. POST without Origin header -> 403 Forbidden
    no_origin = client.post("/projects", json={"name": "X", "repo_path": "$CODE_ROOT/x"})
    assert no_origin.status_code == 403

    # 4. POST with cross-origin Origin -> 403 Forbidden
    evil_origin = client.post(
        "/projects",
        json={"name": "X", "repo_path": "$CODE_ROOT/x"},
        headers={"Origin": "http://evil.attacker.com"},
    )
    assert evil_origin.status_code == 403
