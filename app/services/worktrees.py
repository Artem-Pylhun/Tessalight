"""Isolated Git worktree manager with read-only merge preview and zero auto-merge."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import sqlite3

from app.config import Settings, normalize_working_directory
from app.models import ActorType, WorkItem, WorkItemKind, WorkItemStatus
from app.services import ConflictError, SecurityViolationError, ValidationError
from app.services.git_info import inspect_git_repo, run_git, validate_git_ref
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService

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

    review_status = inspect_worktree_review

