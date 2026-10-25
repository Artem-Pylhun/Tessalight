"""Deterministic project briefing service combining Git, SQLite state, and Obsidian."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import sqlite3

from app.config import Settings
from app.models import (
    Approval,
    ApprovalStatus,
    ExecutionMode,
    Project,
    RunStatus,
    Task,
    TaskStatus,
    TraceEventType,
    WorkflowType,
    WorkItem,
    WorkItemStatus,
)
from app.services.approvals import ApprovalService
from app.services.context_packer import ContextPacker
from app.services.git_info import GitRepoSnapshot, inspect_git_repo
from app.services.obsidian import ObsidianBriefingReader, ObsidianBriefingSnapshot
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService


@dataclass(frozen=True, slots=True)
class ProjectBriefing:
    project: Project
    git: GitRepoSnapshot
    obsidian: ObsidianBriefingSnapshot
    active_work_items: list[WorkItem]
    open_tasks: list[Task]
    pending_approvals: list[Approval]


class BriefingService:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings
        self._projects = ProjectService(conn, settings)
        self._work_items = WorkItemService(conn)
        self._tasks = TaskService(conn)
        self._approvals = ApprovalService(
            conn,
            max_payload_bytes=settings.trace_payload_max_bytes,
            vault_root=settings.vault_root,
        )
        self._runs = RunService(
            conn,
            trace_payload_max_bytes=settings.trace_payload_max_bytes,
            vault_root=settings.vault_root,
        )
        self._packer = ContextPacker(conn, settings)

    @property
    def context_packer(self) -> ContextPacker:
        return self._packer

    def build_briefing(
        self,
        project_id: int,
        *,
        record_run: bool = False,
    ) -> ProjectBriefing:
        project = self._projects.get_project(project_id)
        try:
            repo_path = self._projects.resolve_project_repo(project)
            git_snapshot = inspect_git_repo(repo_path)
        except Exception as exc:
            git_snapshot = GitRepoSnapshot(
                available=False,
                repo_path=project.repo_path,
                error=f"Cannot resolve repository path: {exc}",
            )

        if self._settings.vault_root is not None:
            reader = ObsidianBriefingReader(self._settings.vault_root)
            obs_target = project.obsidian_path
            if obs_target.startswith(("$VAULT_ROOT", "${VAULT_ROOT}")):
                resolved_folder = self._settings.resolve_obsidian_folder(obs_target)
                obs_target = str(resolved_folder) if resolved_folder is not None else ""
            obsidian_snapshot = reader.read_project_context(obs_target)
        else:
            obsidian_snapshot = ObsidianBriefingSnapshot(
                configured=False,
                notice="VAULT_ROOT is not configured.",
            )

        all_items = self._work_items.list_work_items(project.id)
        active_items = [
            item
            for item in all_items
            if item.status not in (WorkItemStatus.DONE, WorkItemStatus.ABANDONED)
        ]
        open_tasks = [
            t
            for t in self._tasks.list_tasks(project.id)
            if t.status in (TaskStatus.OPEN, TaskStatus.IN_PROGRESS)
        ]
        pending_approvals = self._approvals.list_approvals(
            project.id, status=ApprovalStatus.PENDING
        )

        briefing = ProjectBriefing(
            project=project,
            git=git_snapshot,
            obsidian=obsidian_snapshot,
            active_work_items=active_items,
            open_tasks=open_tasks,
            pending_approvals=pending_approvals,
        )

        if record_run:
            run = self._runs.create_run(
                project_id=project.id,
                workflow_type=WorkflowType.BRIEF,
                execution_mode=ExecutionMode.DETERMINISTIC,
                adapter_name="deterministic",
                start_immediately=True,
            )
            self._runs.record_trace(
                run.id,
                TraceEventType.CONTEXT_PACK,
                {
                    "git_branch": git_snapshot.branch,
                    "git_head": git_snapshot.head_short,
                    "git_dirty": git_snapshot.is_dirty,
                    "active_work_items": len(active_items),
                    "open_tasks": len(open_tasks),
                    "obsidian_notes": [n.rel_path for n in obsidian_snapshot.notes],
                },
            )
            self._runs._repo.finalize(
                run.id,
                status=RunStatus.COMPLETED,
                summary_text=(
                    f"Briefing for {project.name}: branch={git_snapshot.branch}, "
                    f"{len(active_items)} active items, {len(obsidian_snapshot.notes)} notes."
                ),
                duration_ms=0,
            )
        return briefing

    def briefing_as_dict(self, project_id: int) -> dict[str, object]:
        return asdict(self.build_briefing(project_id))
