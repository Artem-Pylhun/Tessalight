"""Isolated Git worktree manager with read-only merge preview and zero auto-merge."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any, NamedTuple

from app.config import Settings, normalize_working_directory
from app.models import ActorType, TaskStatus, WorkItem, WorkItemKind, WorkItemStatus
from app.services import ConflictError, SecurityViolationError, ValidationError
from app.services.git_hygiene import (
    ensure_info_exclude,
    find_committed_junk,
    tracked_on_default,
    junk_pathspecs,
    non_junk_dirty_files,
    remove_committed_junk,
    stage_changes_excluding_junk,
)
from app.services.git_info import (
    get_commits_ahead,
    inspect_git_repo,
    run_git,
    validate_git_ref,
)
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService

_WORKTREE_TEST_CACHE: dict[int, dict[str, Any]] = {}


def detect_worktree_test_runner(worktree_path: Path, project_test_command: str = "") -> str:
    """Determine the appropriate test runner command for a project/worktree."""
    clean_custom = project_test_command.strip()
    if clean_custom:
        return clean_custom

    if not worktree_path.exists() or not worktree_path.is_dir():
        return ""

    # 1. .NET / C# projects
    try:
        if (
            list(worktree_path.glob("*.sln"))
            or list(worktree_path.glob("*/*.sln"))
            or list(worktree_path.glob("*.csproj"))
            or list(worktree_path.glob("*/*.csproj"))
        ):
            return "dotnet test"
    except Exception:
        pass

    # 2. Python projects
    if (
        (worktree_path / "pyproject.toml").exists()
        or (worktree_path / "pytest.ini").exists()
        or (worktree_path / "setup.py").exists()
    ):
        if shutil.which("uv"):
            if shutil.which('pytest'):
                return 'pytest'
            return 'uv run --no-sync pytest'
        return "pytest"

    # 3. Node.js / TypeScript projects
    if (worktree_path / "package.json").exists():
        return "npm test"

    # 4. Rust projects
    if (worktree_path / "Cargo.toml").exists():
        return "cargo test"

    # 5. Go projects
    if (worktree_path / "go.mod").exists():
        return "go test ./..."

    # 6. Plain Python scripts with test files but no project metadata
    if _has_python_tests(worktree_path):
        return _plain_python_test_command(worktree_path)

    return ""


# --- Test-run result classification -------------------------------------------------------------------
# A run is ``passed`` (exit 0), ``failed`` (tests ran and some failed) or ``setup_error`` (the runner could
# not run the tests at all: missing runner, bad discovery directory, nothing collected). A setup error is a
# project/test-command problem, never the fault of the code a step just wrote.
TEST_PASSED = "passed"
TEST_FAILED = "failed"
TEST_SETUP_ERROR = "setup_error"


class _SetupPattern(NamedTuple):
    regex: re.Pattern[str]
    reason: str
    # strong: the runner itself is broken, so it applies even when some tests seem to have run.
    strong: bool = False
    # zero_tests: "nothing ran" signals, also checked on exit code 0.
    zero_tests: bool = False


_RUNNER_MODULES = "pytest|nose2?|tox|coverage|unittest2|behave"
SETUP_PATTERNS: tuple[_SetupPattern, ...] = (
    # launching the command
    _SetupPattern(re.compile(r"Failed to execute test runner:", re.I), "the test runner could not be launched", True),
    _SetupPattern(re.compile(r"is not recognized as an internal or external command", re.I), "the test command was not found", True),
    _SetupPattern(re.compile(r"(?:command not found|: not found$|No such file or directory: ['\"]?(?:pytest|npm|cargo|go|dotnet))", re.I | re.M), "the test command was not found", True),
    _SetupPattern(re.compile(r"No module named '?(?:" + _RUNNER_MODULES + r")\b", re.I), "the test runner is not installed", True),
    # unittest discovery of the test directory itself (a project module failing to import inside a test is NOT this)
    _SetupPattern(re.compile(r"Start directory is not importable", re.I), "the unittest start directory is not importable (add tests/__init__.py or change the command)", True),
    _SetupPattern(re.compile(r"Failed to import test module: (?:tests?|\.)\s*$", re.I | re.M), "the test directory itself could not be imported", True),
    # nothing was collected / no tests exist
    _SetupPattern(re.compile(r"^Ran 0 tests?\b", re.I | re.M), "no tests were found", False, True),
    _SetupPattern(re.compile(r"NO TESTS RAN", re.I), "no tests were found", False, True),
    # other ecosystems
    _SetupPattern(re.compile(r"Missing script: [\"']?test", re.I), "package.json has no \"test\" script", True),
    _SetupPattern(re.compile(r"Error: no test specified", re.I), "package.json has no real test script", True),
    _SetupPattern(re.compile(r"no Go files|cannot find main module", re.I), "no Go files to test", True),
    _SetupPattern(re.compile(r"could not find `Cargo\.toml`", re.I), "no Cargo.toml found", True),
    _SetupPattern(re.compile(r"MSB1003|Could not find any project or solution|Specify a project or solution file", re.I), "no .NET project or solution found", True),
)
# pytest exit codes that mean "could not run the tests": 4 usage error, 5 no tests collected.
PYTEST_SETUP_EXIT_CODES = {4: "pytest usage error (bad path or option)", 5: "pytest collected no tests"}
# Output that shows tests really executed (so weak setup patterns must not override a genuine failure).
_TESTS_RAN_RE = re.compile(r"^Ran [1-9]\d* tests?\b|\b[1-9]\d* (?:passed|failed|errors?)\b", re.I | re.M)


def classify_test_result(command: str, exit_code: int, output: str) -> tuple[str, str]:
    """Classify a finished test run as ``(status, reason)``; ``reason`` is empty unless ``setup_error``."""
    text = output or ""
    tokens = [t.lower() for t in re.split(r"[\s\/]+", command or "")]
    is_pytest = any(t.startswith("pytest") or t == "py.test" for t in tokens)
    if exit_code == 0:
        for pat in SETUP_PATTERNS:
            if pat.zero_tests and pat.regex.search(text):
                return TEST_SETUP_ERROR, pat.reason
        return TEST_PASSED, ""
    if is_pytest and exit_code in PYTEST_SETUP_EXIT_CODES:
        return TEST_SETUP_ERROR, PYTEST_SETUP_EXIT_CODES[exit_code]
    for pat in SETUP_PATTERNS:
        if pat.strong and pat.regex.search(text):
            return TEST_SETUP_ERROR, pat.reason
    if not _TESTS_RAN_RE.search(text):
        for pat in SETUP_PATTERNS:
            if not pat.strong and pat.regex.search(text):
                return TEST_SETUP_ERROR, pat.reason
    return TEST_FAILED, ""


# --- Python runner choice -----------------------------------------------------------------------------
_PYTEST_PROBE_CACHE: dict[str, bool] = {}


def pytest_importable(executable: str) -> bool:
    """True if ``executable -c "import pytest"`` succeeds (fixed argv, cached per executable)."""
    if executable in _PYTEST_PROBE_CACHE:
        return _PYTEST_PROBE_CACHE[executable]
    try:
        ok = (
            subprocess.run(
                [executable, "-c", "import pytest"],
                shell=False,
                capture_output=True,
                timeout=30,
                stdin=subprocess.DEVNULL,
            ).returncode
            == 0
        )
    except Exception:
        ok = False
    _PYTEST_PROBE_CACHE[executable] = ok
    return ok


def _has_python_tests(worktree_path: Path) -> bool:
    try:
        return any(worktree_path.glob("test_*.py")) or any((worktree_path / "tests").glob("test_*.py"))
    except Exception:
        return False


def _unittest_command(worktree_path: Path) -> str:
    in_tests = (worktree_path / "tests").is_dir() and any((worktree_path / "tests").glob("test_*.py"))
    return "python -m unittest discover -s tests" if in_tests else "python -m unittest discover -s ."


def _plain_python_test_command(worktree_path: Path) -> str:
    if pytest_importable(sys.executable):
        return "python -m pytest -q"
    return _unittest_command(worktree_path)


def fallback_test_command(worktree_path: Path, command: str) -> str:
    """Another runner worth one retry after ``command`` hit a setup error, or ``""`` if none applies."""
    if not _has_python_tests(worktree_path):
        return ""
    is_unittest = "unittest" in command
    if is_unittest:
        return "python -m pytest -q" if pytest_importable(sys.executable) else ""
    if "pytest" in command:
        return _unittest_command(worktree_path)
    return ""


CODING_WORK_ITEM_KINDS = frozenset(
    {WorkItemKind.FEATURE, WorkItemKind.BUG, WorkItemKind.REFACTOR}
)
TERMINAL_WORK_ITEM_STATUSES = frozenset(
    {WorkItemStatus.DONE, WorkItemStatus.ABANDONED}
)


@dataclass(frozen=True, slots=True)
class WorktreeReviewStatus:
    work_item_id: int
    branch_name: str
    default_branch: str
    worktree_path: str | None
    exists: bool
    is_clean: bool
    dirty_files: list[str] = field(default_factory=list)
    ahead_commits: int = 0
    is_merged_into_default: bool = False
    has_potential_conflicts: bool = False
    diff_stat: str = ""
    # True when the branch tip differs from the default-branch tip (i.e. the branch has commits of its own).
    has_own_commits: bool = False


class WorktreeService:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings
        self._projects = ProjectService(conn, settings)
        self._work_items = WorkItemService(conn)

    @staticmethod
    def build_branch_name(work_item: WorkItem) -> str:
        return validate_git_ref(f"wi/{work_item.id}-{work_item.slug}")

    def _compute_worktree_dir(self, project_slug: str, work_item: WorkItem) -> Path:
        wt_root = self._settings.worktrees_dir.resolve()
        candidate = (wt_root / project_slug / f"wi-{work_item.id}-{work_item.slug}").resolve()
        if not candidate.is_relative_to(wt_root):
            raise SecurityViolationError("Computed worktree path escapes worktrees_dir.")
        return candidate

    def _verify_primary_repo_on_default_branch(
        self, repo_path: Path, default_branch: str
    ) -> None:
        snap = inspect_git_repo(repo_path)
        if not snap.available:
            raise ValidationError(snap.error or f"Invalid Git repository: {repo_path}")
        if snap.branch != default_branch:
            raise ConflictError(
                f"Primary repository checkout must remain on default branch "
                f"{default_branch!r} (currently on {snap.branch!r})."
            )

    def ensure_worktree(
        self,
        work_item_id: int,
        *,
        actor: ActorType | str = ActorType.HUMAN,
    ) -> WorkItem:
        """Create or return an isolated Git worktree and dedicated branch for an active coding work item."""
        item = self._work_items.get_work_item(work_item_id)
        if item.kind not in CODING_WORK_ITEM_KINDS:
            raise ValidationError(
                f"Worktrees are restricted to coding work items (feature, bug, refactor); "
                f"work item {work_item_id} has kind {item.kind!r}."
            )
        if item.status in TERMINAL_WORK_ITEM_STATUSES:
            raise ConflictError(
                f"Cannot create worktree for work item {work_item_id} in terminal status {item.status}."
            )

        project = self._projects.get_project(item.project_id)
        repo_path = self._projects.resolve_project_repo(project)
        default_branch = validate_git_ref(project.default_branch)

        self._verify_primary_repo_on_default_branch(repo_path, default_branch)

        if item.worktree_path and item.branch_name:
            existing_dir = Path(item.worktree_path).resolve()
            if existing_dir.exists():
                return item

        branch_name = item.branch_name or self.build_branch_name(item)
        validate_git_ref(branch_name)
        wt_dir = self._compute_worktree_dir(project.slug, item)
        if wt_dir == repo_path.resolve() or wt_dir.is_relative_to(repo_path.resolve()):
            raise SecurityViolationError(
                "Worktree directory must be isolated outside the primary repository checkout."
            )

        wt_dir.parent.mkdir(parents=True, exist_ok=True)

        # Local-only (.git/info/exclude, untracked): keep bytecode/caches out of every worktree's status.
        ensure_info_exclude(repo_path)

        ref_check = run_git(
            repo_path, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"]
        )
        if ref_check.returncode == 0:
            add_res = run_git(repo_path, ["worktree", "add", str(wt_dir), branch_name])
        else:
            add_res = run_git(
                repo_path,
                ["worktree", "add", "-b", branch_name, str(wt_dir), default_branch],
            )

        if add_res.returncode != 0:
            raise ConflictError(
                f"Failed to create Git worktree: {add_res.stderr.strip() or add_res.stdout.strip()}"
            )

        # Verify primary repository is STILL on default_branch
        self._verify_primary_repo_on_default_branch(repo_path, default_branch)

        return self._work_items.record_worktree_assignment(
            work_item_id,
            branch_name=branch_name,
            worktree_path=str(wt_dir),
            actor=actor,
        )

    def inspect_worktree_review(self, work_item_id: int) -> WorktreeReviewStatus:
        """Perform strictly read-only ancestry, status, diff, and conflict-preview checks."""
        item = self._work_items.get_work_item(work_item_id)
        project = self._projects.get_project(item.project_id)
        repo_path = self._projects.resolve_project_repo(project)
        default_branch = validate_git_ref(project.default_branch)
        branch_name = item.branch_name or self.build_branch_name(item)
        validate_git_ref(branch_name)

        wt_exists = False
        is_clean = True
        dirty_files: list[str] = []

        if item.worktree_path:
            wt_path = Path(item.worktree_path).resolve()
            if wt_path.exists():
                wt_exists = True
                wt_snap = inspect_git_repo(wt_path, max_commits=1)
                is_clean = not wt_snap.is_dirty
                dirty_files = wt_snap.dirty_files

        ref_exists = (
            run_git(
                repo_path, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"]
            ).returncode
            == 0
        )

        ahead_commits = 0
        is_merged = False
        has_own_commits = False
        has_conflicts = False
        diff_stat = ""

        if ref_exists:
            ahead_res = run_git(
                repo_path, ["rev-list", "--count", f"{default_branch}..{branch_name}"]
            )
            if ahead_res.returncode == 0 and ahead_res.stdout.strip().isdigit():
                ahead_commits = int(ahead_res.stdout.strip())

            anc_res = run_git(
                repo_path,
                ["merge-base", "--is-ancestor", branch_name, default_branch],
            )
            is_merged = anc_res.returncode == 0
            tip = run_git(repo_path, ["rev-parse", "--verify", f"refs/heads/{branch_name}"])
            base = run_git(repo_path, ["rev-parse", "--verify", f"refs/heads/{default_branch}"])
            has_own_commits = (
                tip.returncode == 0
                and base.returncode == 0
                and tip.stdout.strip() != base.stdout.strip()
            )

            diff_res = run_git(
                repo_path,
                ["diff", "--stat", f"{default_branch}...{branch_name}"],
            )
            if diff_res.returncode == 0:
                diff_stat = diff_res.stdout.strip()

            if not is_merged:
                mt_res = run_git(
                    repo_path,
                    ["merge-tree", "--write-tree", default_branch, branch_name],
                )
                has_conflicts = mt_res.returncode != 0

        return WorktreeReviewStatus(
            work_item_id=item.id,
            branch_name=branch_name,
            default_branch=default_branch,
            worktree_path=item.worktree_path,
            exists=wt_exists,
            is_clean=is_clean,
            dirty_files=dirty_files,
            ahead_commits=ahead_commits,
            is_merged_into_default=is_merged,
            has_potential_conflicts=has_conflicts,
            diff_stat=diff_stat,
            has_own_commits=has_own_commits,
        )

    def remove_worktree(
        self,
        work_item_id: int,
        *,
        force_discard: bool = False,
        actor: ActorType | str = ActorType.HUMAN,
    ) -> WorkItem:
        """Safely remove an isolated worktree without ever deleting the Git branch."""
        resolved_actor = ActorType(str(actor))
        if force_discard and resolved_actor != ActorType.HUMAN:
            raise SecurityViolationError(
                "Only a human may confirm discarding unmerged or dirty worktree changes."
            )

        item = self._work_items.get_work_item(work_item_id)
        if not item.worktree_path:
            raise ValidationError(f"Work item {work_item_id} has no active worktree assigned.")

        normalized_wt = normalize_working_directory(item.worktree_path)

        open_sess = self._conn.execute(
            """
            SELECT id, session_kind, status FROM agent_sessions
            WHERE status IN ('ACTIVE', 'PAUSED')
              AND (work_item_id = ? OR working_directory = ? OR working_directory = ?)
            LIMIT 1
            """,
            (work_item_id, normalized_wt, item.worktree_path),
        ).fetchone()
        if open_sess is not None:
            raise ConflictError(
                f"Cannot remove worktree while {open_sess['session_kind']} session "
                f"{open_sess['id']} is {open_sess['status']}."
            )

        non_terminal_run = self._conn.execute(
            """
            SELECT id, status FROM runs
            WHERE status IN ('QUEUED', 'RUNNING', 'PAUSED_ON_USER')
              AND (work_item_id = ? OR working_directory = ? OR working_directory = ?)
            LIMIT 1
            """,
            (work_item_id, normalized_wt, item.worktree_path),
        ).fetchone()
        if non_terminal_run is not None:
            raise ConflictError(
                f"Cannot remove worktree while run {non_terminal_run['id']} is {non_terminal_run['status']}."
            )

        project = self._projects.get_project(item.project_id)
        repo_path = self._projects.resolve_project_repo(project)
        review = self.inspect_worktree_review(work_item_id)

        if not force_discard:
            if not review.is_clean:
                raise ConflictError(
                    "Refusing to remove dirty worktree without explicit human force_discard."
                )
            if not review.is_merged_into_default:
                raise ConflictError(
                    f"Refusing to remove worktree: branch {review.branch_name!r} is not merged "
                    f"into {review.default_branch!r}."
                )

        wt_path = Path(item.worktree_path).resolve()
        if wt_path.exists():
            cmd = ["worktree", "remove"]
            if force_discard:
                cmd.append("--force")
            cmd.extend(["--", str(wt_path)])
            rm_res = run_git(repo_path, cmd)
            if rm_res.returncode != 0:
                raise ConflictError(
                    f"git worktree remove failed: {rm_res.stderr.strip() or rm_res.stdout.strip()}"
                )

        return self._work_items.record_worktree_removal(
            work_item_id,
            actor=resolved_actor,
            discarded=force_discard,
        )

    def get_worktree_diff(self, work_item_id: int) -> dict[str, Any]:
        """Compute comprehensive PR review diff: commits ahead, branch diff, uncommitted changes, and mergeability."""
        item = self._work_items.get_work_item(work_item_id)
        project = self._projects.get_project(item.project_id)
        repo_path = self._projects.resolve_project_repo(project)
        default_branch = validate_git_ref(project.default_branch)
        branch_name = item.branch_name or self.build_branch_name(item)
        validate_git_ref(branch_name)

        review = self.inspect_worktree_review(work_item_id)
        commits = get_commits_ahead(repo_path, branch_name, default_branch)

        # Diff between default_branch and feature branch
        branch_diff = ""
        diff_res = run_git(
            repo_path,
            ["diff", f"{default_branch}...{branch_name}"],
        )
        if diff_res.returncode == 0:
            branch_diff = diff_res.stdout

        # Check commits behind default_branch
        behind_commits = 0
        behind_res = run_git(
            repo_path,
            ["rev-list", "--count", f"{branch_name}..{default_branch}"],
        )
        if behind_res.returncode == 0 and behind_res.stdout.strip().isdigit():
            behind_commits = int(behind_res.stdout.strip())

        # Uncommitted diff inside worktree (if worktree exists and is dirty)
        uncommitted_diff = ""
        has_active_conflict = False
        conflicted_files: list[str] = []
        if item.worktree_path:
            wt_path = Path(item.worktree_path).resolve()
            if wt_path.exists():
                # Mark untracked new files with intent-to-add so git diff includes newly created files
                run_git(wt_path, ["add", "-N", "--", ".", *junk_pathspecs(wt_path)])
                wt_diff_res = run_git(wt_path, ["diff", "HEAD"])
                if wt_diff_res.returncode == 0 and wt_diff_res.stdout.strip():
                    uncommitted_diff = wt_diff_res.stdout
                cf_res = run_git(wt_path, ["diff", "--name-only", "--diff-filter=U"])
                if cf_res.returncode == 0 and cf_res.stdout.strip():
                    conflicted_files = [f.strip() for f in cf_res.stdout.splitlines() if f.strip()]
                    has_active_conflict = len(conflicted_files) > 0

        # Merge conflict preview details
        conflict_preview = ""
        potential_conflicted_files: list[str] = []
        if review.has_potential_conflicts:
            mt_res = run_git(
                repo_path,
                ["merge-tree", "--write-tree", default_branch, branch_name],
            )
            conflict_preview = mt_res.stdout or mt_res.stderr
            if conflict_preview:
                for line in conflict_preview.splitlines():
                    line_str = line.strip()
                    if "CONFLICT (" in line_str and " in " in line_str:
                        parts = line_str.split(" in ", 1)
                        if len(parts) == 2:
                            potential_conflicted_files.append(parts[1].strip())
                    elif line_str.startswith("CONFLICT (") and "):" in line_str:
                        parts = line_str.split("):", 1)
                        if len(parts) == 2:
                            potential_conflicted_files.append(parts[1].strip().split()[0])
        potential_conflicted_files = sorted(list(set(potential_conflicted_files)))

        can_merge = (
            not review.has_potential_conflicts
            and not has_active_conflict
            and not review.is_merged_into_default
            and (review.ahead_commits > 0 or not review.is_clean)
        )

        # Remote tracking check
        has_remote = False
        remote_branch = ""
        remote_ahead = 0
        remote_behind = 0
        try:
            remotes_res = run_git(repo_path, ["remote"])
            if remotes_res.returncode == 0 and "origin" in remotes_res.stdout.split():
                has_remote = True
                rem_ref = run_git(repo_path, ["rev-parse", "--verify", f"origin/{branch_name}"])
                if rem_ref.returncode == 0:
                    remote_branch = f"origin/{branch_name}"
                    cnt_res = run_git(
                        repo_path,
                        ["rev-list", "--left-right", "--count", f"{branch_name}...{remote_branch}"],
                    )
                    if cnt_res.returncode == 0 and cnt_res.stdout.strip():
                        parts = cnt_res.stdout.strip().split()
                        if len(parts) >= 2:
                            remote_ahead = int(parts[0])
                            remote_behind = int(parts[1])
        except Exception:
            pass

        # Test runner detection and last result
        detected_test_command = detect_worktree_test_runner(
            Path(item.worktree_path).resolve() if item.worktree_path else repo_path,
            project.test_command,
        )
        last_test_result = _WORKTREE_TEST_CACHE.get(item.id)

        from app.services.pr_comments import PRCommentService, parse_diff_with_comments
        from app.services.security_scanner import SecurityScannerService

        comment_svc = PRCommentService(self._conn)
        active_comments = comment_svc.list_comments(item.id)
        parsed_branch_diff = parse_diff_with_comments(branch_diff, active_comments)
        parsed_uncommitted_diff = parse_diff_with_comments(uncommitted_diff, active_comments)
        last_audit_result = SecurityScannerService.get_cached_audit(item.id)

        wt_exists_now = bool(item.worktree_path and Path(item.worktree_path).exists())
        generated_files: list[str] = []
        generated_on_main: list[str] = []
        if wt_exists_now:
            _wt_resolved = Path(item.worktree_path).resolve()
            generated_files = find_committed_junk(_wt_resolved, default_branch)
            generated_on_main = tracked_on_default(_wt_resolved, generated_files, default_branch)

        # Cheap, read-only hints for the "Merge into main" button (the route re-checks everything).
        merge_blockers: list[str] = []
        primary_snap = inspect_git_repo(repo_path, max_commits=1)
        if primary_snap.available and primary_snap.branch != default_branch:
            merge_blockers.append(f"primary checkout is on {primary_snap.branch}, not {default_branch}")
        if primary_snap.available and primary_snap.is_dirty:
            merge_blockers.append(f"{default_branch} checkout has uncommitted changes")
        if (
            last_test_result
            and wt_exists_now
            and last_test_result.get("head_sha") == self._head_sha(Path(item.worktree_path).resolve())
            and last_test_result.get("status") not in (TEST_PASSED, TEST_SETUP_ERROR)
        ):
            merge_blockers.append("tests are failing on the latest commit")
        if review.has_potential_conflicts:
            merge_blockers.append("merge conflicts predicted")

        return {
            "work_item_id": item.id,
            "title": item.title,
            "item_status": str(item.status),
            "branch_name": branch_name,
            "default_branch": default_branch,
            "worktree_path": item.worktree_path,
            "repo_path": str(repo_path),
            "review": review,
            "commits": commits,
            "behind_commits": behind_commits,
            "has_active_conflict": has_active_conflict,
            "conflicted_files": conflicted_files,
            "branch_diff": branch_diff,
            "uncommitted_diff": uncommitted_diff,
            "parsed_branch_diff": parsed_branch_diff,
            "parsed_uncommitted_diff": parsed_uncommitted_diff,
            "comments": active_comments,
            "conflict_preview": conflict_preview,
            "potential_conflicted_files": potential_conflicted_files,
            "can_merge": can_merge,
            "has_remote": has_remote,
            "remote_branch": remote_branch,
            "remote_ahead": remote_ahead,
            "remote_behind": remote_behind,
            "detected_test_command": detected_test_command,
            "last_test_result": last_test_result,
            "last_audit_result": last_audit_result,
            "conflicts": self.inspect_worktree_conflicts(item.id),
            "changed_files": self.changed_files(item.id),
            "generated_files": generated_files,
            "generated_on_main": generated_on_main,
            "merge_blockers": merge_blockers,
        }

    def run_worktree_tests(
        self,
        work_item_id: int,
        *,
        custom_command: str | None = None,
        timeout_sec: int = 120,
    ) -> dict[str, Any]:
        """Execute automated tests inside the isolated worktree directory and record results."""
        item = self._work_items.get_work_item(work_item_id)
        if not item.worktree_path:
            raise ValidationError(f"Work item #{work_item_id} has no active worktree.")

        wt_dir = Path(item.worktree_path).resolve()
        if not wt_dir.exists() or not wt_dir.is_dir():
            raise ValidationError(f"Worktree directory {wt_dir} does not exist.")

        project = self._projects.get_project(item.project_id)
        test_cmd = (custom_command or "").strip()
        explicit = bool(test_cmd or project.test_command.strip())
        if not test_cmd:
            test_cmd = detect_worktree_test_runner(wt_dir, project.test_command)

        if not test_cmd:
            raise ValidationError(
                f"No test command configured or detected for project {project.name!r}."
            )
        if not shlex.split(test_cmd):
            raise ValidationError("Empty test command.")

        # Generated files committed on the branch would pollute the tested/merged tree: untrack them first.
        try:
            remove_committed_junk(wt_dir, validate_git_ref(project.default_branch))
        except Exception:
            pass
        head_sha = self._head_sha(wt_dir)
        exit_code, combined_output, duration_ms = self._execute_test_command(wt_dir, test_cmd, timeout_sec)
        status, reason = classify_test_result(test_cmd, exit_code, combined_output)
        fallback_from = ""
        if status == TEST_SETUP_ERROR and not explicit:
            # The auto-detected runner could not run: retry once with another runner for plain Python repos.
            alt = fallback_test_command(wt_dir, test_cmd)
            if alt and alt != test_cmd:
                alt_exit, alt_out, alt_ms = self._execute_test_command(wt_dir, alt, timeout_sec)
                alt_status, alt_reason = classify_test_result(alt, alt_exit, alt_out)
                if alt_status != TEST_SETUP_ERROR:
                    fallback_from = test_cmd
                    test_cmd, exit_code, combined_output = alt, alt_exit, alt_out
                    duration_ms += alt_ms
                    status, reason = alt_status, alt_reason

        result = {
            "work_item_id": work_item_id,
            "command": test_cmd,
            "command_source": "project setting" if explicit else "auto-detected",
            "passed": status == TEST_PASSED,
            "status": status,
            "reason": reason,
            "exit_code": exit_code,
            "output": combined_output or "(No console output produced)",
            "duration_ms": duration_ms,
            "executed_at": datetime.now(timezone.utc).isoformat(),
            "head_sha": head_sha,
        }
        if fallback_from:
            result["fallback_from"] = fallback_from

        _WORKTREE_TEST_CACHE[work_item_id] = result
        return result

    @staticmethod
    def _execute_test_command(wt_dir: Path, test_cmd: str, timeout_sec: int) -> tuple[int, str, int]:
        """Run ``test_cmd`` (fixed argv, shell=False) in ``wt_dir``; returns ``(exit_code, output, duration_ms)``."""
        cmd_parts = shlex.split(test_cmd)
        # Resolve binary path safely on Windows
        resolved_bin = shutil.which(cmd_parts[0]) or cmd_parts[0]
        if cmd_parts[0] in ("python", "python3") and sys.executable:
            resolved_bin = sys.executable
        exec_args = [resolved_bin, *cmd_parts[1:]]

        start_time = time.monotonic()
        try:
            proc = subprocess.run(
                exec_args,
                cwd=str(wt_dir),
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                stdin=subprocess.DEVNULL,
            )
            exit_code = proc.returncode
            combined_output = "\n".join(filter(None, [proc.stdout.strip(), proc.stderr.strip()]))
        except subprocess.TimeoutExpired:
            exit_code = 124
            combined_output = f"Test execution timed out after {timeout_sec} seconds."
        except Exception as exc:
            exit_code = 1
            combined_output = f"Failed to execute test runner: {exc}"
        duration_ms = int((time.monotonic() - start_time) * 1000)

        # Limit output to 50KB to preserve memory and UI responsiveness
        if len(combined_output) > 50_000:
            combined_output = combined_output[:25_000] + "\n... [truncated] ...\n" + combined_output[-25_000:]
        return exit_code, combined_output, duration_ms

    def stream_worktree_tests(
        self,
        work_item_id: int,
        *,
        custom_command: str | None = None,
        timeout_sec: int = 120,
    ):
        """Execute automated tests inside the worktree directory and yield real-time SSE lines."""
        import json

        item = self._work_items.get_work_item(work_item_id)
        if not item.worktree_path:
            yield f"event: error\ndata: {json.dumps({'error': f'Work item #{work_item_id} has no active worktree.'})}\n\n"
            return

        wt_dir = Path(item.worktree_path).resolve()
        if not wt_dir.exists() or not wt_dir.is_dir():
            yield f"event: error\ndata: {json.dumps({'error': f'Worktree directory {wt_dir} does not exist.'})}\n\n"
            return

        project = self._projects.get_project(item.project_id)
        test_cmd = (custom_command or "").strip()
        if not test_cmd:
            test_cmd = detect_worktree_test_runner(wt_dir, project.test_command)

        if not test_cmd:
            yield f"event: error\ndata: {json.dumps({'error': f'No test command detected for project {project.name}.'})}\n\n"
            return

        cmd_parts = shlex.split(test_cmd)
        if not cmd_parts:
            yield f"event: error\ndata: {json.dumps({'error': 'Empty test command.'})}\n\n"
            return

        resolved_bin = shutil.which(cmd_parts[0]) or cmd_parts[0]
        if cmd_parts[0] in ("python", "python3") and sys.executable:
            resolved_bin = sys.executable
        exec_args = [resolved_bin, *cmd_parts[1:]]

        yield f"event: start\ndata: {json.dumps({'command': test_cmd, 'work_item_id': work_item_id, 'worktree': str(wt_dir)})}\n\n"

        start_time = time.monotonic()
        output_lines: list[str] = []
        proc = None
        try:
            proc = subprocess.Popen(
                exec_args,
                cwd=str(wt_dir),
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                stdin=subprocess.DEVNULL,
            )

            if proc.stdout:
                for line in iter(proc.stdout.readline, ""):
                    cleaned = line.rstrip("\r\n")
                    output_lines.append(cleaned)
                    yield f"event: log\ndata: {json.dumps({'line': cleaned})}\n\n"

            proc.wait(timeout=timeout_sec)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            if proc:
                try:
                    proc.kill()
                except Exception:
                    pass
            exit_code = 124
            timeout_msg = f"Test execution timed out after {timeout_sec} seconds."
            output_lines.append(timeout_msg)
            yield f"event: log\ndata: {json.dumps({'line': timeout_msg})}\n\n"
        except Exception as exc:
            if proc:
                try:
                    proc.kill()
                except Exception:
                    pass
            exit_code = 1
            err_msg = f"Failed to execute test runner: {exc}"
            output_lines.append(err_msg)
            yield f"event: log\ndata: {json.dumps({'line': err_msg})}\n\n"

        duration_ms = int((time.monotonic() - start_time) * 1000)
        combined_output = "\n".join(output_lines)
        if len(combined_output) > 50_000:
            combined_output = combined_output[:25_000] + "\n... [truncated] ...\n" + combined_output[-25_000:]

        status, reason = classify_test_result(test_cmd, exit_code, combined_output)
        result = {
            "work_item_id": work_item_id,
            "command": test_cmd,
            "command_source": "project setting" if (custom_command or project.test_command.strip()) else "auto-detected",
            "passed": exit_code == 0 and status == TEST_PASSED,
            "status": status,
            "reason": reason,
            "exit_code": exit_code,
            "output": combined_output or "(No console output produced)",
            "duration_ms": duration_ms,
            "executed_at": datetime.now(timezone.utc).isoformat(),
            "head_sha": self._head_sha(wt_dir),
        }

        _WORKTREE_TEST_CACHE[work_item_id] = result
        yield f"event: result\ndata: {json.dumps(result)}\n\n"
        yield f"event: done\ndata: {json.dumps({'passed': status == TEST_PASSED, 'status': status, 'reason': reason, 'exit_code': exit_code})}\n\n"

    def audit_worktree_dependencies(
        self, work_item_id: int, timeout_sec: int = 60
    ) -> dict[str, Any]:
        """Execute local dependency and vulnerability audit inside the isolated worktree."""
        item = self._work_items.get_work_item(work_item_id)
        if not item.worktree_path:
            raise ValidationError(f"Work item #{work_item_id} has no active worktree.")
        from app.services.security_scanner import SecurityScannerService

        scanner = SecurityScannerService(timeout_sec=timeout_sec)
        return scanner.run_worktree_audit(item.id, Path(item.worktree_path))

    def discard_worktree_uncommitted(self, work_item_id: int) -> dict[str, Any]:
        """Discard uncommitted modifications inside the isolated worktree directory."""
        item = self._work_items.get_work_item(work_item_id)
        if not item.worktree_path:
            raise ValidationError(f"Work item #{work_item_id} has no active worktree.")
        wt_dir = Path(item.worktree_path).resolve()
        if not wt_dir.exists() or not wt_dir.is_dir():
            raise ValidationError(f"Worktree directory {wt_dir} does not exist.")

        # Discard tracked file modifications safely
        run_git(wt_dir, ["checkout", "--", "."])

        return {
            "work_item_id": work_item_id,
            "status": "clean",
            "message": "Discarded uncommitted changes in worktree.",
        }

    def undo_last_worktree_commit(self, work_item_id: int) -> dict[str, Any]:
        """Safely revert the latest commit on this worktree branch using git revert."""
        item = self._work_items.get_work_item(work_item_id)
        if not item.worktree_path:
            raise ValidationError(f"Work item #{work_item_id} has no active worktree.")
        wt_dir = Path(item.worktree_path).resolve()
        if not wt_dir.exists() or not wt_dir.is_dir():
            raise ValidationError(f"Worktree directory {wt_dir} does not exist.")

        review = self.inspect_worktree_review(work_item_id)
        if review.ahead_commits < 1:
            raise ValidationError("Worktree branch has no commits ahead of default branch to revert.")

        proc = run_git(wt_dir, ["revert", "HEAD", "--no-edit"])
        if proc.returncode != 0:
            raise ConflictError(f"Cannot revert commit: {proc.stderr or proc.stdout}")

        updated_review = self.inspect_worktree_review(work_item_id)
        return {
            "work_item_id": work_item_id,
            "status": "reverted",
            "ahead_commits": updated_review.ahead_commits,
            "message": "Reverted latest commit on worktree branch.",
        }

    def archive_worktree(
        self,
        work_item_id: int,
        *,
        actor: ActorType | str = ActorType.HUMAN,
    ) -> dict[str, Any]:
        """Safely remove worktree and tag the branch into archive/ for permanent auditability."""
        resolved_actor = ActorType(str(actor))
        if resolved_actor != ActorType.HUMAN:
            raise SecurityViolationError("Only a human reviewer may archive a worktree.")

        item = self._work_items.get_work_item(work_item_id)
        if not item.worktree_path:
            raise ValidationError(f"Work item #{work_item_id} has no active worktree.")

        project = self._projects.get_project(item.project_id)
        repo_path = self._projects.resolve_project_repo(project)
        branch_name = item.branch_name or self.build_branch_name(item)

        # Ensure no active runs or sessions
        normalized_wt = normalize_working_directory(item.worktree_path)
        open_sess = self._conn.execute(
            """
            SELECT id, session_kind, status FROM agent_sessions
            WHERE status IN ('ACTIVE', 'PAUSED')
              AND (work_item_id = ? OR working_directory = ? OR working_directory = ?)
            LIMIT 1
            """,
            (work_item_id, normalized_wt, item.worktree_path),
        ).fetchone()
        if open_sess is not None:
            raise ConflictError(f"Cannot archive worktree while agent session {open_sess['id']} is active.")

        non_terminal_run = self._conn.execute(
            """
            SELECT id, status FROM runs
            WHERE status IN ('QUEUED', 'RUNNING', 'PAUSED_ON_USER')
              AND (work_item_id = ? OR working_directory = ? OR working_directory = ?)
            LIMIT 1
            """,
            (work_item_id, normalized_wt, item.worktree_path),
        ).fetchone()
        if non_terminal_run is not None:
            raise ConflictError(
                f"Cannot archive worktree while run {non_terminal_run['id']} is {non_terminal_run['status']}."
            )

        # Create tag for archive tracking (safe, non-destructive, permanent)
        archive_tag = f"archive/wi-{item.id}-{item.slug}"
        run_git(repo_path, ["tag", "-f", archive_tag, branch_name])

        # Remove worktree directory safely
        wt_path = Path(item.worktree_path).resolve()
        if wt_path.exists():
            rm_res = run_git(repo_path, ["worktree", "remove", "--force", "--", str(wt_path)])
            if rm_res.returncode != 0:
                raise ConflictError(f"git worktree remove failed: {rm_res.stderr.strip() or rm_res.stdout.strip()}")

        self._work_items.record_worktree_removal(
            work_item_id,
            actor=resolved_actor,
            discarded=False,
        )

        return {
            "work_item_id": work_item_id,
            "archived": True,
            "tag": archive_tag,
            "branch_name": branch_name,
            "message": f"Worktree successfully archived and tagged as {archive_tag}.",
        }

    def push_worktree_branch(
        self,
        work_item_id: int,
        *,
        remote: str = "origin",
        actor: ActorType | str = ActorType.HUMAN,
    ) -> dict[str, Any]:
        """Safely push worktree feature branch to remote (non-force, human-authorized only)."""
        resolved_actor = ActorType(str(actor))
        if resolved_actor != ActorType.HUMAN:
            raise SecurityViolationError("Only a human may authorize a Git push.")

        item = self._work_items.get_work_item(work_item_id)
        if not item.branch_name:
            raise ValidationError(f"Work item {work_item_id} has no branch.")
        branch_name = validate_git_ref(item.branch_name)

        project = self._projects.get_project(item.project_id)
        repo_path = self._projects.resolve_project_repo(project)

        remotes_res = run_git(repo_path, ["remote"])
        if remotes_res.returncode != 0 or remote not in remotes_res.stdout.split():
            raise ValidationError(
                f"No remote repository '{remote}' configured for this project. "
                "Push is only available for repositories with a configured remote Git origin."
            )

        # Ensure changes in worktree are committed before pushing
        if item.worktree_path:
            wt_path = Path(item.worktree_path).resolve()
            if wt_path.exists():
                wt_snap = inspect_git_repo(wt_path)
                if wt_snap.is_dirty:
                    stage_changes_excluding_junk(wt_path)
                    c_msg = f"Work in progress before pushing {branch_name}"
                    run_git(
                        wt_path,
                        [
                            "-c", "user.name=Tessella",
                            "-c", "user.email=tessella@local",
                            "commit", "-m", c_msg,
                        ],
                    )

        push_res = run_git(
            repo_path,
            ["push", "-u", remote, branch_name],
            allow_human_push=True,
        )
        if push_res.returncode != 0:
            raise ConflictError(f"git push failed: {push_res.stderr.strip() or push_res.stdout.strip()}")

        return {
            "work_item_id": work_item_id,
            "branch_name": branch_name,
            "remote": remote,
            "success": True,
            "message": f"Successfully pushed {branch_name} to {remote}.",
        }

    def fetch_remote(
        self,
        project_id: int,
        *,
        remote: str = "origin",
    ) -> dict[str, Any]:
        """Fetch latest branches/tags from remote repository."""
        project = self._projects.get_project(project_id)
        repo_path = self._projects.resolve_project_repo(project)
        res = run_git(repo_path, ["fetch", "--prune", remote])
        return {
            "project_id": project_id,
            "success": res.returncode == 0,
            "message": f"Fetched updates from {remote}." if res.returncode == 0 else (res.stderr.strip() or res.stdout.strip()),
        }

    def sync_worktree_with_main(
        self,
        work_item_id: int,
        *,
        actor: ActorType | str = ActorType.HUMAN,
    ) -> dict[str, Any]:
        """Pull/merge latest commits from primary default branch (e.g. main) into the worktree branch.

        If clean, commits the merge.
        If merge conflicts occur, flags conflicted files so agent or human can resolve.
        """
        item = self._work_items.get_work_item(work_item_id)
        if not item.worktree_path or not item.branch_name:
            raise ValidationError(f"Work item {work_item_id} has no allocated worktree.")

        wt_path = Path(item.worktree_path).resolve()
        if not wt_path.exists():
            raise ValidationError(f"Worktree path does not exist on disk: {wt_path}")

        project = self._projects.get_project(item.project_id)
        default_branch = validate_git_ref(project.default_branch)

        # Check if worktree is currently dirty
        wt_snap = inspect_git_repo(wt_path)
        if wt_snap.is_dirty:
            stage_changes_excluding_junk(wt_path)
            c_msg = f"Work in progress before sync with {default_branch}"
            run_git(
                wt_path,
                [
                    "-c", "user.name=Tessella",
                    "-c", "user.email=tessella@local",
                    "commit", "-m", c_msg,
                ],
            )

        merge_msg = f"Sync with {default_branch} into {item.branch_name}"
        merge_res = run_git(
            wt_path,
            [
                "-c", "user.name=Tessella",
                "-c", "user.email=tessella@local",
                "merge", default_branch, "-m", merge_msg,
            ],
            allow_human_merge=True,
        )

        if merge_res.returncode != 0:
            diff_res = run_git(wt_path, ["diff", "--name-only", "--diff-filter=U"])
            conflicted = [f.strip() for f in diff_res.stdout.splitlines() if f.strip()]
            return {
                "success": False,
                "has_conflict": True,
                "conflicted_files": conflicted,
                "message": f"Merge conflict detected while syncing with {default_branch}.",
            }

        return {
            "success": True,
            "has_conflict": False,
            "conflicted_files": [],
            "message": f"Successfully synced with {default_branch}.",
        }

    def abort_worktree_sync(
        self,
        work_item_id: int,
    ) -> dict[str, Any]:
        """Abort an in-progress merge conflict inside the worktree."""
        item = self._work_items.get_work_item(work_item_id)
        if not item.worktree_path:
            raise ValidationError(f"Work item {work_item_id} has no allocated worktree.")
        wt_path = Path(item.worktree_path).resolve()
        abort_res = run_git(
            wt_path,
            ["merge", "--abort"],
            allow_human_merge=True,
        )
        return {
            "success": abort_res.returncode == 0,
            "message": "Merge sync aborted." if abort_res.returncode == 0 else abort_res.stderr.strip(),
        }

    def inspect_worktree_conflicts(self, work_item_id: int) -> dict[str, Any]:
        """Detect and parse merge conflicts inside the isolated worktree for visual resolution."""
        item = self._work_items.get_work_item(work_item_id)
        if not item.worktree_path:
            return {"in_conflict": False, "conflicted_files": [], "count": 0}

        wt_path = Path(item.worktree_path).resolve()
        if not wt_path.exists():
            return {"in_conflict": False, "conflicted_files": [], "count": 0}

        diff_res = run_git(wt_path, ["diff", "--name-only", "--diff-filter=U"])
        if diff_res.returncode != 0 or not diff_res.stdout.strip():
            return {"in_conflict": False, "conflicted_files": [], "count": 0}

        file_names = [f.strip() for f in diff_res.stdout.splitlines() if f.strip()]
        details: list[dict[str, Any]] = []

        for rel_file in file_names:
            file_path = (wt_path / rel_file).resolve()
            content = ""
            conflict_count = 0
            if file_path.exists() and file_path.is_file() and file_path.is_relative_to(wt_path):
                try:
                    content = file_path.read_text(encoding="utf-8", errors="replace")
                    conflict_count = content.count("<<<<<<<")
                except Exception:
                    pass

            c_diff = run_git(wt_path, ["diff", "--", rel_file])
            preview = (
                c_diff.stdout.strip()
                if c_diff.returncode == 0 and c_diff.stdout.strip()
                else content[:2000]
            )

            details.append(
                {
                    "path": rel_file,
                    "conflict_count": conflict_count or 1,
                    "preview": preview[:5000],
                }
            )

        return {
            "in_conflict": True,
            "conflicted_files": details,
            "count": len(details),
        }

    def resolve_worktree_file_conflict(
        self,
        work_item_id: int,
        file_path: str,
        resolution: str,
        *,
        actor: ActorType | str = ActorType.HUMAN,
    ) -> dict[str, Any]:
        """Resolve a conflicted file in the worktree: 'ours' (worktree) or 'theirs' (main)."""
        resolved_actor = ActorType(str(actor))
        if resolved_actor != ActorType.HUMAN:
            raise SecurityViolationError("Only a human actor may resolve merge conflicts.")

        item = self._work_items.get_work_item(work_item_id)
        if not item.worktree_path:
            raise ValidationError(f"Work item {work_item_id} has no allocated worktree.")

        wt_path = Path(item.worktree_path).resolve()
        if not wt_path.exists():
            raise ValidationError(f"Worktree path does not exist on disk: {wt_path}")

        clean_file = file_path.strip().replace("\\", "/")
        target = (wt_path / clean_file).resolve()
        if not target.is_relative_to(wt_path):
            raise ValidationError("Target file path escapes worktree boundary.")

        mode = resolution.strip().lower()
        if mode not in ("ours", "theirs"):
            raise ValidationError(f"Invalid resolution {mode!r}; must be 'ours' or 'theirs'.")

        checkout_flag = f"--{mode}"
        co_res = run_git(wt_path, ["checkout", checkout_flag, "--", clean_file])
        if co_res.returncode != 0:
            raise ConflictError(
                f"Failed to checkout {mode} version: {co_res.stderr.strip() or co_res.stdout.strip()}"
            )

        add_res = run_git(wt_path, ["add", "--", clean_file])
        if add_res.returncode != 0:
            raise ConflictError(f"Failed to stage resolved file: {add_res.stderr.strip()}")

        # Check remaining conflicts
        rem = run_git(wt_path, ["diff", "--name-only", "--diff-filter=U"])
        remaining_files = [f.strip() for f in rem.stdout.splitlines() if f.strip()]

        committed = False
        if not remaining_files:
            project = self._projects.get_project(item.project_id)
            default_branch = project.default_branch
            c_msg = f"Resolve merge conflicts with {default_branch}"
            commit_res = run_git(
                wt_path,
                [
                    "-c", "user.name=Tessella",
                    "-c", "user.email=tessella@local",
                    "commit", "-m", c_msg,
                ],
                allow_human_merge=True,
            )
            committed = commit_res.returncode == 0

        return {
            "success": True,
            "resolved_file": clean_file,
            "resolution": mode,
            "remaining_conflicts": remaining_files,
            "all_resolved": len(remaining_files) == 0,
            "committed": committed,
            "message": f"Resolved {clean_file} using {mode}."
            + (" All conflicts resolved and committed!" if committed else ""),
        }

    # ------------------------------------------------------------------ review helpers

    def _active_run_row(self, item: WorkItem):
        normalized_wt = normalize_working_directory(item.worktree_path) if item.worktree_path else ""
        return self._conn.execute(
            """
            SELECT id, status FROM runs
            WHERE status IN ('QUEUED', 'RUNNING', 'PAUSED_ON_USER')
              AND (work_item_id = ? OR (working_directory != '' AND (working_directory = ? OR working_directory = ?)))
            LIMIT 1
            """,
            (item.id, normalized_wt, item.worktree_path or ""),
        ).fetchone()

    @staticmethod
    def _head_sha(path: Path) -> str:
        res = run_git(path, ["rev-parse", "HEAD"])
        return res.stdout.strip() if res.returncode == 0 else ""

    def changed_files(self, work_item_id: int) -> list[dict[str, Any]]:
        """Files changed on the branch vs the default branch: ``[{path, status A|M|D, binary}]``."""
        item = self._work_items.get_work_item(work_item_id)
        project = self._projects.get_project(item.project_id)
        repo_path = self._projects.resolve_project_repo(project)
        default_branch = validate_git_ref(project.default_branch)
        branch_name = item.branch_name or self.build_branch_name(item)
        validate_git_ref(branch_name)
        rng = f"{default_branch}...{branch_name}"
        names = run_git(repo_path, ["diff", "--name-status", "--no-renames", "-z", rng])
        if names.returncode != 0:
            return []
        binary: set[str] = set()
        num = run_git(repo_path, ["diff", "--numstat", "--no-renames", "-z", rng])
        if num.returncode == 0:
            for rec in num.stdout.split("\0"):
                parts = rec.split("\t", 2)
                if len(parts) == 3 and parts[0] == "-" and parts[1] == "-":
                    binary.add(parts[2])
        tokens = names.stdout.split("\0")
        files: list[dict[str, Any]] = []
        i = 0
        while i + 1 < len(tokens):
            status, path = tokens[i].strip(), tokens[i + 1]
            i += 2
            if not status or not path:
                continue
            files.append({"path": path, "status": status[0], "binary": path in binary})
        return sorted(files, key=lambda f: f["path"])

    def remove_generated_files(
        self, work_item_id: int, *, actor: ActorType | str = ActorType.HUMAN
    ) -> dict[str, Any]:
        """Untrack generated files (bytecode, caches...) committed on the branch; files stay on disk."""
        if ActorType(str(actor)) != ActorType.HUMAN:
            raise SecurityViolationError("Only a human may remove generated files from a branch.")
        item = self._work_items.get_work_item(work_item_id)
        if not item.worktree_path or not Path(item.worktree_path).exists():
            raise ValidationError(f"Work item #{work_item_id} has no worktree on disk.")
        if self._active_run_row(item) is not None:
            raise ConflictError("Cannot change the branch while a run is active.")
        project = self._projects.get_project(item.project_id)
        default_branch = validate_git_ref(project.default_branch)
        wt_path = Path(item.worktree_path).resolve()
        removed = remove_committed_junk(wt_path, default_branch)
        return {
            "work_item_id": work_item_id,
            "removed": removed,
            "message": (
                f"Removed {len(removed)} generated file(s) from the branch (kept on disk)."
                if removed
                else "No generated files are committed on this branch."
            ),
        }

    @staticmethod
    def _clean_review_path(raw: str) -> str:
        clean = str(raw or "").strip().replace("\\", "/")
        parts = clean.split("/")
        if (
            not clean
            or "\x00" in clean
            or clean.startswith("/")
            or (len(clean) > 1 and clean[1] == ":")
            or any(p in ("", ".", "..") for p in parts)
        ):
            raise ValidationError("File path must be a relative path inside the worktree.")
        if any(p.startswith(".") for p in parts):
            raise ValidationError("Dotfiles and .git paths cannot be removed from the review panel.")
        return clean

    def remove_file_from_branch(
        self,
        work_item_id: int,
        path: str,
        *,
        actor: ActorType | str = ActorType.HUMAN,
    ) -> dict[str, Any]:
        """Human review action: undo one file's changes with a revertible commit (never a reset).

        Added on the branch: ``git rm`` + commit. Modified/deleted: restore the default-branch
        version with ``git checkout <default> -- path`` + commit.
        """
        if ActorType(str(actor)) != ActorType.HUMAN:
            raise SecurityViolationError("Only a human may remove files from a branch.")
        clean = self._clean_review_path(path)
        item = self._work_items.get_work_item(work_item_id)
        if item.status in TERMINAL_WORK_ITEM_STATUSES:
            raise ConflictError(f"Work item {work_item_id} is {item.status}.")
        if not item.worktree_path or not Path(item.worktree_path).exists():
            raise ValidationError(f"Work item #{work_item_id} has no worktree on disk.")
        wt_path = Path(item.worktree_path).resolve()
        target = (wt_path / clean).resolve()
        if not target.is_relative_to(wt_path):
            raise SecurityViolationError("Target file path escapes the worktree.")
        run_row = self._active_run_row(item)
        if run_row is not None:
            raise ConflictError(f"Cannot change files while run {run_row['id']} is {run_row['status']}.")
        snap = inspect_git_repo(wt_path, max_commits=1)
        if non_junk_dirty_files(snap.dirty_files):
            raise ConflictError("The worktree has uncommitted changes: commit or discard them first.")

        project = self._projects.get_project(item.project_id)
        default_branch = validate_git_ref(project.default_branch)
        by_path = {f["path"]: f["status"] for f in self.changed_files(work_item_id)}
        status = by_path.get(clean)
        if status is None:
            raise ValidationError(f"{clean} is not changed on this branch.")

        if status == "A":
            res = run_git(wt_path, ["rm", "-q", "--", clean])
            message = f"Remove {clean} (review)"
            verb = "Removed"
        else:
            res = run_git(wt_path, ["checkout", default_branch, "--", clean])
            message = f"Restore {clean} from {default_branch} (review)"
            verb = "Restored"
        if res.returncode != 0:
            raise ConflictError(f"git failed: {res.stderr.strip() or res.stdout.strip()}")
        commit = run_git(
            wt_path,
            ["-c", "user.name=Tessella", "-c", "user.email=tessella@local", "commit", "-q", "-m", message],
        )
        if commit.returncode != 0:
            raise ConflictError(f"git commit failed: {commit.stderr.strip() or commit.stdout.strip()}")
        return {
            "work_item_id": work_item_id,
            "path": clean,
            "action": "removed" if status == "A" else "restored",
            "commit_message": message,
            "message": f"{verb} {clean} (committed; revert the commit to undo).",
        }

    def _predict_conflicts(self, repo_path: Path, default_branch: str, branch_name: str) -> bool:
        """True if merging ``branch_name`` into ``default_branch`` would conflict (read-only)."""
        mt = run_git(repo_path, ["merge-tree", "--write-tree", default_branch, branch_name])
        if mt.returncode == 0:
            return False
        if mt.returncode == 1:
            return True
        # Older git without --write-tree: classic three-way merge-tree, look for conflict markers.
        base = run_git(repo_path, ["merge-base", default_branch, branch_name])
        if base.returncode != 0:
            return True
        old = run_git(repo_path, ["merge-tree", base.stdout.strip(), default_branch, branch_name])
        return old.returncode != 0 or "<<<<<<<" in old.stdout

    def merge_into_default(
        self,
        work_item_id: int,
        *,
        actor: ActorType | str = ActorType.HUMAN,
    ) -> dict[str, Any]:
        """Human-clicked "Merge into main": preflight, ``git merge --no-ff`` in the primary checkout, cleanup.

        Every refusal raises ``ConflictError`` before anything changes (apart from the optional
        generated-files cleanup commit on the branch). A merge that fails midway is aborted with
        ``git merge --abort``. Never --force, reset, rebase, push or ``commit -a``.
        """
        resolved_actor = ActorType(str(actor))
        if resolved_actor != ActorType.HUMAN:
            raise SecurityViolationError("Only a human actor may merge into the default branch.")

        item = self._work_items.get_work_item(work_item_id)
        if item.status in TERMINAL_WORK_ITEM_STATUSES:
            raise ConflictError(f"Cannot merge work item {work_item_id} in terminal status {item.status}.")
        if item.status != WorkItemStatus.READY_FOR_REVIEW:
            raise ConflictError(
                f"Work item {work_item_id} is {item.status}; it must be READY_FOR_REVIEW to merge."
            )

        project = self._projects.get_project(item.project_id)
        repo_path = self._projects.resolve_project_repo(project)
        default_branch = validate_git_ref(project.default_branch)
        branch_name = item.branch_name or self.build_branch_name(item)
        validate_git_ref(branch_name)

        run_row = self._active_run_row(item)
        if run_row is not None:
            raise ConflictError(f"Cannot merge while run {run_row['id']} is {run_row['status']}.")

        ref_exists = (
            run_git(repo_path, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"]).returncode == 0
        )
        if not ref_exists:
            raise ConflictError(f"Branch {branch_name} does not exist.")

        ensure_info_exclude(repo_path)  # bytecode/caches must not count as "dirty"

        wt_path: Path | None = None
        if item.worktree_path and Path(item.worktree_path).exists():
            wt_path = Path(item.worktree_path).resolve()
            wt_snap = inspect_git_repo(wt_path, max_commits=1)
            if non_junk_dirty_files(wt_snap.dirty_files):
                raise ConflictError(
                    "The worktree has uncommitted changes: commit or discard them first "
                    "(they would not be part of the merge)."
                )

        primary = inspect_git_repo(repo_path, max_commits=1)
        if not primary.available:
            raise ConflictError(primary.error or f"Invalid Git repository: {repo_path}")
        if primary.branch != default_branch:
            raise ConflictError(
                f"The primary checkout is on {primary.branch!r}, not {default_branch!r}: "
                f"switch it back to {default_branch} first."
            )
        status_res = run_git(repo_path, ["status", "--porcelain"])
        if status_res.returncode != 0 or status_res.stdout.strip():
            raise ConflictError(
                f"The primary checkout ({default_branch}) has uncommitted changes: "
                "commit or stash them before merging."
            )

        removed_generated: list[str] = []
        if wt_path is not None:
            removed_generated = remove_committed_junk(wt_path, default_branch)

        ahead_res = run_git(repo_path, ["rev-list", "--count", f"{default_branch}..{branch_name}"])
        ahead = (
            int(ahead_res.stdout.strip())
            if ahead_res.returncode == 0 and ahead_res.stdout.strip().isdigit()
            else 0
        )
        if ahead < 1:
            raise ConflictError(
                f"{branch_name} has no commits ahead of {default_branch}: nothing to merge."
            )

        tests_note = ""
        if wt_path is not None:
            head_sha = self._head_sha(wt_path)
            result = _WORKTREE_TEST_CACHE.get(work_item_id)
            if not result or result.get("head_sha") != head_sha:
                try:
                    result = self.run_worktree_tests(work_item_id)
                except ValidationError:
                    result = None  # no test runner configured or detected
            if result is None:
                tests_note = "no test runner, merged untested"
            elif result.get("status") == TEST_SETUP_ERROR:
                tests_note = f"tests could not run ({result.get('reason') or 'setup error'}), merged untested"
            elif not result.get("passed"):
                raise ConflictError(
                    f"Tests are failing on {branch_name} ({result.get('reason') or 'see test output'}): "
                    "fix them before merging."
                )

        if self._predict_conflicts(repo_path, default_branch, branch_name):
            raise ConflictError(
                f"Merging {branch_name} into {default_branch} would conflict: "
                f"use Sync with {default_branch} and resolve the conflicts first."
            )

        head_before = self._head_sha(repo_path)
        merge_msg = f"Merge {branch_name}: {item.title}"
        merge_res = run_git(
            repo_path,
            [
                "-c", "user.name=Tessella",
                "-c", "user.email=tessella@local",
                "merge", "--no-ff", "--no-edit", "-m", merge_msg, branch_name,
            ],
            allow_human_merge=True,
        )
        if merge_res.returncode != 0:
            summary = (merge_res.stderr.strip() or merge_res.stdout.strip() or "git merge failed")[:600]
            run_git(repo_path, ["merge", "--abort"], allow_human_merge=True)
            if self._head_sha(repo_path) != head_before:
                summary += f" (WARNING: {default_branch} HEAD changed; inspect the primary checkout)"
            raise ConflictError(f"Merge failed and was aborted: {summary}")

        merge_commit = self._head_sha(repo_path)[:8]
        warnings: list[str] = []
        if tests_note:
            warnings.append(tests_note)
        try:
            cleanup = self.merge_and_cleanup_worktree(work_item_id, actor=resolved_actor, via_merge=True)
        except ConflictError as exc:
            return {
                "work_item_id": work_item_id,
                "branch_name": branch_name,
                "default_branch": default_branch,
                "merged": True,
                "merge_commit": merge_commit,
                "removed_generated": removed_generated,
                "warnings": [*warnings, f"merged, but cleanup failed: {exc}. Use Confirm merged to finish."],
                "status": str(WorkItemStatus.READY_FOR_REVIEW),
            }
        cleanup.update(
            {
                "merged": True,
                "merge_commit": merge_commit,
                "removed_generated": removed_generated,
                "warnings": [*warnings, *cleanup.get("warnings", [])],
            }
        )
        return cleanup

    def merge_and_cleanup_worktree(
        self,
        work_item_id: int,
        *,
        actor: ActorType | str = ActorType.HUMAN,
        commit_message: str | None = None,
        via_merge: bool = False,
    ) -> dict[str, Any]:
        """Confirm-only: verify the branch is ALREADY merged, clean up, and mark DONE.

        This method never runs ``git merge`` itself (``merge_into_default`` does, human-clicked).
        The branch must already be merged; this method only checks ancestry, removes the clean worktree with a
        non-forced ``git worktree remove``, deletes the branch with safe ``git branch -d``
        and marks the work item DONE. ``commit_message`` is accepted for backward
        compatibility and ignored: nothing is ever auto-committed.
        """
        del commit_message
        resolved_actor = ActorType(str(actor))
        if resolved_actor != ActorType.HUMAN:
            raise SecurityViolationError(
                "Only a human actor may confirm a merge and cleanup."
            )

        item = self._work_items.get_work_item(work_item_id)
        if item.status in TERMINAL_WORK_ITEM_STATUSES:
            raise ConflictError(
                f"Cannot confirm merge for work item {work_item_id} in terminal status {item.status}."
            )
        if item.status != WorkItemStatus.READY_FOR_REVIEW:
            raise ConflictError(
                f"Work item {work_item_id} is {item.status}; move it to READY_FOR_REVIEW "
                "before confirming the merge."
            )

        project = self._projects.get_project(item.project_id)
        repo_path = self._projects.resolve_project_repo(project)
        default_branch = validate_git_ref(project.default_branch)
        branch_name = item.branch_name or self.build_branch_name(item)
        validate_git_ref(branch_name)

        # 1. Guard against running background runs
        normalized_wt = (
            normalize_working_directory(item.worktree_path) if item.worktree_path else ""
        )
        non_terminal_run = self._conn.execute(
            """
            SELECT id, status FROM runs
            WHERE status IN ('QUEUED', 'RUNNING', 'PAUSED_ON_USER')
              AND (work_item_id = ? OR (working_directory != '' AND (working_directory = ? OR working_directory = ?)))
            LIMIT 1
            """,
            (work_item_id, normalized_wt, item.worktree_path or ""),
        ).fetchone()
        if non_terminal_run is not None:
            raise ConflictError(
                f"Cannot confirm merge while run {non_terminal_run['id']} is {non_terminal_run['status']}."
            )

        # 2. The human must already have merged the branch (read-only ancestry check).
        ref_exists = (
            run_git(
                repo_path, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"]
            ).returncode
            == 0
        )
        anc_res = run_git(
            repo_path,
            ["merge-base", "--is-ancestor", branch_name, default_branch],
        )
        if not ref_exists or anc_res.returncode != 0:
            raise ConflictError(
                f"Branch {branch_name} is not merged into {default_branch} yet. "
                f"Merge it yourself: cd {repo_path} && git merge --no-ff {branch_name} "
                "— then click Confirm merged again."
            )

        # 3. Never auto-commit: uncommitted worktree changes would be lost from the merge.
        wt_path: Path | None = None
        if item.worktree_path:
            candidate = Path(item.worktree_path).resolve()
            if candidate.exists():
                wt_path = candidate
                if inspect_git_repo(wt_path).is_dirty:
                    raise ConflictError(
                        "The worktree has uncommitted changes: commit or discard them first "
                        "(they are not part of the merge)."
                    )

        # End any open coding/research sessions for this work item.
        open_sess_rows = self._conn.execute(
            """
            SELECT id FROM agent_sessions
            WHERE status IN ('ACTIVE', 'PAUSED')
              AND (work_item_id = ? OR (working_directory != '' AND (working_directory = ? OR working_directory = ?)))
            """,
            (work_item_id, normalized_wt, item.worktree_path or ""),
        ).fetchall()
        if open_sess_rows:
            from app.services.sessions import SessionService
            sess_svc = SessionService(self._conn, self._settings)
            for row in open_sess_rows:
                sess_svc.end_session(row["id"])

        head_res = run_git(repo_path, ["rev-parse", default_branch])
        merge_sha = head_res.stdout.strip()[:8] if head_res.returncode == 0 else ""
        warnings: list[str] = []

        # 4. Remove the (clean) worktree: no --force.
        worktree_removed = True
        if item.worktree_path:
            if wt_path is not None:
                rm_res = run_git(repo_path, ["worktree", "remove", "--", str(wt_path)])
                if rm_res.returncode != 0:
                    worktree_removed = False
                    warnings.append(
                        "worktree not removed: "
                        + (rm_res.stderr.strip() or rm_res.stdout.strip() or "git worktree remove failed")
                    )
            run_git(repo_path, ["worktree", "prune"])
            if worktree_removed:
                self._work_items.record_worktree_removal(
                    work_item_id,
                    actor=resolved_actor,
                    discarded=False,
                )

        # 5. Safe local branch deletion (-d only, never -D). Needs the worktree gone.
        branch_deleted = False
        if worktree_removed:
            del_res = run_git(
                repo_path,
                ["branch", "-d", branch_name],
                allow_safe_branch_delete=True,
            )
            branch_deleted = del_res.returncode == 0
            if not branch_deleted:
                warnings.append(
                    "branch not deleted: "
                    + (del_res.stderr.strip() or del_res.stdout.strip() or "git branch -d failed")
                )
        else:
            warnings.append(f"branch {branch_name} kept because its worktree is still present")

        # 6. Mark DONE (item is READY_FOR_REVIEW here).
        updated_item = self._work_items.transition_status(
            work_item_id,
            WorkItemStatus.DONE,
            actor=resolved_actor,
            reason=(
                f"Human merged {branch_name} into {default_branch} via Tessella ({merge_sha})"
                if via_merge
                else f"Human confirmed {branch_name} merged into {default_branch} ({merge_sha})"
            ),
        )

        # Auto-complete all open plan tasks belonging to this work item.
        from app.services.tasks import TaskService
        task_svc = TaskService(self._conn)
        for t in task_svc.list_tasks(item.project_id, work_item_id=work_item_id):
            if str(t.status) != "DONE":
                task_svc.update_task_status(t.id, TaskStatus.DONE)

        return {
            "work_item_id": work_item_id,
            "branch_name": branch_name,
            "default_branch": default_branch,
            "merge_sha": merge_sha,
            "branch_deleted": branch_deleted,
            "worktree_removed": worktree_removed,
            "warnings": warnings,
            "status": str(updated_item.status),
        }

    confirm_merged_and_cleanup = merge_and_cleanup_worktree

    review_status = inspect_worktree_review

