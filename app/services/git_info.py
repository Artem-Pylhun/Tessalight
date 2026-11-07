"""Deterministic, safe, read-only Git inspection and subprocess guard."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
import re
import subprocess

from app.services import SecurityViolationError, ValidationError

FORBIDDEN_GIT_SUBCOMMANDS = frozenset({"merge", "rebase", "push"})
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")


@dataclass(frozen=True, slots=True)
class GitCommitSummary:
    sha: str
    short_sha: str
    subject: str
    committed_at: str


@dataclass(frozen=True, slots=True)
class GitWorktreeEntry:
    path: str
    head_sha: str
    branch: str | None


@dataclass(frozen=True, slots=True)
class GitRepoSnapshot:
    available: bool
    repo_path: str
    branch: str = ""
    head_sha: str = ""
    head_short: str = ""
    is_dirty: bool = False
    dirty_files: list[str] = field(default_factory=list)
    recent_commits: list[GitCommitSummary] = field(default_factory=list)
    worktrees: list[GitWorktreeEntry] = field(default_factory=list)
    upstream_branch: str = ""
    behind_upstream: int = 0
    ahead_upstream: int = 0
    error: str | None = None


def validate_git_ref(ref: str) -> str:
    """Validate a branch or commit ref, blocking option injection and path traversal."""
    cleaned = ref.strip()
    if not cleaned:
        raise ValidationError("Git ref cannot be empty.")
    if cleaned.startswith("-"):
        raise SecurityViolationError(f"Unsafe Git ref starting with '-': {cleaned!r}")
    if (
        not _SAFE_REF_RE.match(cleaned)
        or ".." in cleaned
        or "@{" in cleaned
        or cleaned.endswith(".lock")
        or cleaned.endswith("/")
        or "//" in cleaned
    ):
        raise ValidationError(f"Invalid Git ref: {cleaned!r}")
    return cleaned


def _extract_git_subcommand(args: Sequence[str]) -> tuple[str, tuple[str, ...]]:
    """Locate the primary git subcommand and its trailing arguments."""
    idx = 0
    n = len(args)
    while idx < n:
        token = args[idx]
        if token.lower() == "git":
            idx += 1
            continue
        if token in ("-c", "-C", "--git-dir", "--work-tree"):
            idx += 2
            continue
        if token.startswith("-"):
            idx += 1
            continue
        return token.lower(), tuple(args[idx + 1 :])
    return "", ()


def assert_safe_git_args(
    args: Sequence[str],
    *,
    allow_human_merge: bool = False,
    allow_safe_branch_delete: bool = False,
    allow_human_push: bool = False,
) -> list[str]:
    """Enforce AGENTS.md Git safety rules prior to subprocess invocation."""
    if isinstance(args, (str, bytes)) or not args:
        raise SecurityViolationError("Git arguments must be a non-empty sequence of strings.")

    arg_list = [str(a) for a in args]
    subcmd, rest = _extract_git_subcommand(arg_list)

    if subcmd in FORBIDDEN_GIT_SUBCOMMANDS:
        if subcmd == "merge" and allow_human_merge:
            # Human-authorized merge: permit git merge with safe arguments (rebase remains permanently forbidden)
            pass
        elif subcmd == "push" and allow_human_push:
            # Human-authorized push: permit safe push without force
            for token in rest:
                if token in ("--force", "-f", "--force-with-lease") or token.startswith(("-f", "+")):
                    raise SecurityViolationError(
                        "Forbidden destructive force push. Only standard non-force pushes are allowed."
                    )
        else:
            raise SecurityViolationError(
                f"Forbidden Git subcommand {subcmd!r}: Tessella never merges, rebases, or pushes without explicit human confirmation."
            )

    if subcmd == "branch":
        for token in rest:
            if token == "-D" or token.startswith("-D"):
                raise SecurityViolationError(
                    "Forbidden destructive Git branch deletion (-D). Only safe deletion (-d) after verified merge is allowed."
                )
            if token in ("-d", "--delete") or token.startswith(("-d", "--delete")):
                if not allow_safe_branch_delete:
                    raise SecurityViolationError(
                        "Forbidden destructive Git branch deletion: must be explicitly human-authorized."
                    )

    if subcmd == "reset" and "--hard" in rest:
        raise SecurityViolationError("Forbidden destructive 'git reset --hard'.")

    if subcmd == "clean" and any(t.startswith("-f") or t == "--force" for t in rest):
        raise SecurityViolationError("Forbidden destructive 'git clean -f'.")

    return arg_list


def run_git(
    repo_path: Path,
    args: Sequence[str],
    *,
    allow_human_merge: bool = False,
    allow_safe_branch_delete: bool = False,
    allow_human_push: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a validated Git command with shell=False and fixed argument array."""
    safe_args = assert_safe_git_args(
        args,
        allow_human_merge=allow_human_merge,
        allow_safe_branch_delete=allow_safe_branch_delete,
        allow_human_push=allow_human_push,
    )
    return subprocess.run(
        ["git", *safe_args],
        cwd=str(repo_path),
        stdin=subprocess.DEVNULL,
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=20,
    )


def _parse_worktree_porcelain(output: str) -> list[GitWorktreeEntry]:
    entries: list[GitWorktreeEntry] = []
    current_path = ""
    current_head = ""
    current_branch: str | None = None

    for raw_line in output.splitlines() + [""]:
        line = raw_line.strip()
        if not line:
            if current_path:
                entries.append(
                    GitWorktreeEntry(
                        path=current_path,
                        head_sha=current_head,
                        branch=current_branch,
                    )
                )
            current_path = ""
            current_head = ""
            current_branch = None
            continue

        if line.startswith("worktree "):
            current_path = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            current_head = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            if ref.startswith("refs/heads/"):
                current_branch = ref[len("refs/heads/") :]
            else:
                current_branch = ref

    return entries


def inspect_git_repo(repo_path: Path, *, max_commits: int = 5) -> GitRepoSnapshot:
    """Deterministically inspect local Git repository state in read-only mode."""
    resolved = repo_path.resolve()
    if not resolved.exists() or not resolved.is_dir():
        return GitRepoSnapshot(
            available=False,
            repo_path=str(resolved),
            error=f"Repository directory does not exist: {resolved}",
        )

    inside = run_git(resolved, ["rev-parse", "--is-inside-work-tree"])
    if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
        return GitRepoSnapshot(
            available=False,
            repo_path=str(resolved),
            error="Directory is not a Git repository.",
        )

    branch_res = run_git(resolved, ["symbolic-ref", "--short", "-q", "HEAD"])
    branch = branch_res.stdout.strip() if branch_res.returncode == 0 else "DETACHED"

    head_res = run_git(resolved, ["rev-parse", "--verify", "HEAD"])
    head_sha = head_res.stdout.strip() if head_res.returncode == 0 else ""
    head_short = head_sha[:8] if head_sha else ""

    status_res = run_git(resolved, ["status", "--porcelain"])
    dirty_lines = [
        line[3:].strip() if len(line) > 3 else line.strip()
        for line in status_res.stdout.splitlines()
        if line.strip()
    ]

    commits: list[GitCommitSummary] = []
    if head_sha:
        log_res = run_git(
            resolved,
            [
                "log",
                f"-n{int(max_commits)}",
                "--format=%H%x1f%h%x1f%s%x1f%cI",
            ],
        )
        if log_res.returncode == 0:
            for line in log_res.stdout.splitlines():
                parts = line.split("\x1f")
                if len(parts) == 4:
                    commits.append(
                        GitCommitSummary(
                            sha=parts[0],
                            short_sha=parts[1],
                            subject=parts[2],
                            committed_at=parts[3],
                        )
                    )

    wt_res = run_git(resolved, ["worktree", "list", "--porcelain"])
    worktrees = _parse_worktree_porcelain(wt_res.stdout) if wt_res.returncode == 0 else []

    upstream_branch = ""
    behind_upstream = 0
    ahead_upstream = 0
    if branch and branch != "DETACHED":
        up_res = run_git(resolved, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"])
        if up_res.returncode == 0 and up_res.stdout.strip():
            upstream_branch = up_res.stdout.strip()
            rev_res = run_git(
                resolved,
                ["rev-list", "--left-right", "--count", f"HEAD...{upstream_branch}"],
            )
            if rev_res.returncode == 0 and rev_res.stdout.strip():
                parts = rev_res.stdout.strip().split()
                if len(parts) >= 2:
                    try:
                        ahead_upstream = int(parts[0])
                        behind_upstream = int(parts[1])
                    except ValueError:
                        pass

    return GitRepoSnapshot(
        available=True,
        repo_path=str(resolved),
        branch=branch,
        head_sha=head_sha,
        head_short=head_short,
        is_dirty=len(dirty_lines) > 0,
        dirty_files=dirty_lines,
        recent_commits=commits,
        worktrees=worktrees,
        upstream_branch=upstream_branch,
        behind_upstream=behind_upstream,
        ahead_upstream=ahead_upstream,
    )


def get_commits_ahead(
    repo_path: Path,
    branch: str,
    default_branch: str,
    *,
    max_commits: int = 20,
) -> list[GitCommitSummary]:
    """Return commits on `branch` ahead of `default_branch` in safe read-only mode."""
    resolved = repo_path.resolve()
    if not resolved.exists() or not resolved.is_dir():
        return []
    valid_branch = validate_git_ref(branch)
    valid_default = validate_git_ref(default_branch)
    log_res = run_git(
        resolved,
        [
            "log",
            f"-n{int(max_commits)}",
            "--format=%H%x1f%h%x1f%s%x1f%cI",
            f"{valid_default}..{valid_branch}",
        ],
    )
    commits: list[GitCommitSummary] = []
    if log_res.returncode == 0:
        for line in log_res.stdout.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 4:
                commits.append(
                    GitCommitSummary(
                        sha=parts[0],
                        short_sha=parts[1],
                        subject=parts[2],
                        committed_at=parts[3],
                    )
                )
    return commits

