"""Keep generated/junk files (bytecode, caches, build output) out of work item branches.

All Git calls go through ``run_git`` (``shell=False``, fixed argv). Nothing here merges,
rebases, pushes, resets or touches the working tree except ``git rm --cached`` (index only).
"""

from __future__ import annotations

from fnmatch import fnmatch
from pathlib import Path

from app.services.git_info import run_git

# Directory names that are never worth committing.
JUNK_DIRS: tuple[str, ...] = (
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
    "coverage",
    "htmlcov",
    ".tox",
)
# Directory name patterns (matched against a single path component).
JUNK_DIR_GLOBS: tuple[str, ...] = ("*.egg-info",)
# File name patterns (matched against the basename).
JUNK_FILE_GLOBS: tuple[str, ...] = ("*.pyc", "*.pyo", ".DS_Store", "Thumbs.db", ".coverage", "*.log")

# Names that are legitimately tracked in some repos: only treated as junk when the repo does not
# already track files under them (checked via ``git ls-files`` / the default branch tree).
AMBIGUOUS_DIRS: frozenset[str] = frozenset({"dist", "build", "coverage"})

# Patterns appended (once) to the shared ``.git/info/exclude``. Ambiguous dirs are left out on purpose.
INFO_EXCLUDE_PATTERNS: tuple[str, ...] = (
    "__pycache__/",
    "*.pyc",
    "*.pyo",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    "node_modules/",
    ".venv/",
    "venv/",
    "*.egg-info/",
    ".DS_Store",
    "Thumbs.db",
    ".coverage",
    "htmlcov/",
    ".tox/",
    "*.log",
)

CLEANUP_COMMIT_MESSAGE = "Remove generated files from branch"
_IDENT = ["-c", "user.name=Tessella", "-c", "user.email=tessella@local"]


def is_junk_path(path: str, *, keep_dirs: frozenset[str] | set[str] = frozenset()) -> bool:
    """True if ``path`` (repo-relative, forward slashes) lives in/under a junk dir or is a junk file.

    ``keep_dirs`` lists ambiguous dir names (dist/build/coverage) that must NOT count as junk.
    """
    norm = path.replace("\\", "/")
    if norm.endswith("/"):
        norm += "_"  # a directory entry: judge it by its components
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return False
    for comp in parts[:-1]:
        if comp in JUNK_DIRS and comp not in keep_dirs:
            return True
        if any(fnmatch(comp, g) for g in JUNK_DIR_GLOBS):
            return True
    name = parts[-1]
    return any(fnmatch(name, g) for g in JUNK_FILE_GLOBS)


def _tracked_paths(wt_path: Path, ref: str | None = None) -> list[str]:
    if ref:
        res = run_git(wt_path, ["ls-tree", "-r", "--name-only", ref])
    else:
        res = run_git(wt_path, ["ls-files"])
    if res.returncode != 0:
        return []
    return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]


def _tracked_ambiguous(paths: list[str]) -> set[str]:
    """Ambiguous dir names (dist/build/coverage) under which the repo already tracks files."""
    found: set[str] = set()
    for p in paths:
        for comp in p.split("/")[:-1]:
            if comp in AMBIGUOUS_DIRS:
                found.add(comp)
    return found


def junk_pathspecs(wt_path: Path) -> list[str]:
    """Git ``:(exclude,glob)`` pathspecs for junk, skipping ambiguous dirs the repo already tracks."""
    keep = _tracked_ambiguous(_tracked_paths(wt_path))
    specs: list[str] = []
    for d in JUNK_DIRS:
        if d not in keep:
            specs.append(f":(exclude,glob)**/{d}/**")
    for g in JUNK_DIR_GLOBS:
        specs.append(f":(exclude,glob)**/{g}/**")
    for g in JUNK_FILE_GLOBS:
        specs.append(f":(exclude,glob)**/{g}")
    return specs


def stage_changes_excluding_junk(wt_path: Path):
    """``git add -A`` for everything except generated files (working tree is never modified)."""
    return run_git(wt_path, ["add", "-A", "--", ".", *junk_pathspecs(wt_path)])


def non_junk_dirty_files(dirty_files: list[str]) -> list[str]:
    """Filter ``git status --porcelain``-style entries (or bare paths) down to non-junk paths."""
    out: list[str] = []
    for entry in dirty_files:
        _status, _, path = entry.strip().partition(" ")
        path = path.strip() or entry.strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        path = path.strip().strip('"')
        if not is_junk_path(path):
            out.append(entry)
    return out


def ensure_info_exclude(repo_path: Path) -> bool:
    """Append missing junk patterns to the shared ``.git/info/exclude`` (local, untracked).

    Idempotent: only patterns not already present are appended. Returns True if the file changed.
    """
    res = run_git(repo_path, ["rev-parse", "--git-common-dir"])
    if res.returncode != 0 or not res.stdout.strip():
        return False
    common = Path(res.stdout.strip())
    if not common.is_absolute():
        common = (repo_path / common)
    exclude = (common.resolve() / "info" / "exclude")
    try:
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    except OSError:
        return False
    present = {ln.strip() for ln in existing.splitlines()}
    missing = [p for p in INFO_EXCLUDE_PATTERNS if p not in present]
    if not missing:
        return False
    block = ""
    if existing and not existing.endswith("\n"):
        block += "\n"
    block += "# Tessella: generated files are never committed to work item branches\n"
    block += "\n".join(missing) + "\n"
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(block)
    except OSError:
        return False
    return True


def find_committed_junk(wt_path: Path, default_branch: str) -> list[str]:
    """Junk files tracked at the branch HEAD, whether added or modified on the branch.

    Includes junk that is already tracked on ``default_branch`` (committed before junk exclusion
    existed): on the next branch those files show up as "modified".
    """
    keep = _tracked_ambiguous(_tracked_paths(wt_path, default_branch))
    paths = [p for p in _tracked_paths(wt_path) if is_junk_path(p, keep_dirs=keep)]
    return sorted(set(paths))


def tracked_on_default(wt_path: Path, paths: list[str], default_branch: str) -> list[str]:
    """The subset of ``paths`` that is also tracked on ``default_branch``."""
    on_default = set(_tracked_paths(wt_path, default_branch))
    return [p for p in paths if p in on_default]


def remove_committed_junk(wt_path: Path, default_branch: str) -> list[str]:
    """Untrack branch-added junk (``git rm --cached``) and commit; files stay on disk. Returns paths."""
    paths = find_committed_junk(wt_path, default_branch)
    if not paths:
        return []
    staged = run_git(wt_path, ["diff", "--cached", "--name-only"])
    if staged.returncode != 0 or staged.stdout.strip():
        return []  # never fold unrelated staged work into the cleanup commit
    rm = run_git(wt_path, ["rm", "-r", "--cached", "-q", "--", *paths])
    if rm.returncode != 0:
        return []
    commit = run_git(wt_path, [*_IDENT, "commit", "-q", "-m", CLEANUP_COMMIT_MESSAGE])
    if commit.returncode != 0:
        run_git(wt_path, ["reset", "-q", "--", *paths])  # mixed reset of the index only
        return []
    return paths
