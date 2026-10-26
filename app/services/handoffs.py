"""End-session handoff workflow service synthesizing branch status, tasks, and proposals."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from app.agents.base import AgentRunRequest, CodingAgentAdapter
from app.config import Settings
from app.models import (
    Approval,
    ExecutionMode,
    ProposalType,
    RunStatus,
    SessionStatus,
    TraceEventType,
    WorkflowType,
    slugify,
    utc_now_iso,
)
from app.security import redact_secrets
from app.services import NotFoundError, ValidationError
from app.services.approvals import ApprovalService
from app.services.context_packer import ContextPacker
from app.services.git_info import GitCommitSummary, get_commits_ahead, inspect_git_repo
from app.services.projects import ProjectService
from app.services.runs import RunService
from app.services.sessions import SessionService
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeReviewStatus, WorktreeService


@dataclass(frozen=True, slots=True)
class HandoffResult:
    project_id: int
    work_item_id: int | None
    session_id: int | None
    run_id: int
    handoff_approval: Approval
    findings_approval: Approval | None
    decisions_approval: Approval | None
    note_rel_path: str
    note_content: str


def _clean_list_input(raw: list[str] | str | None) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        lines = [line.strip().lstrip("-*•0123456789. ") for line in raw.splitlines()]
        return [ln for ln in lines if ln]
    return [str(item).strip().lstrip("-*•0123456789. ") for item in raw if str(item).strip()]


def _extract_relative_vault_folder(raw_obsidian_path: str, project_slug: str) -> str:
    cleaned = raw_obsidian_path.strip().replace("\\", "/")
    cleaned = re.sub(r"^\$\{?VAULT_ROOT\}?[/\\]?", "", cleaned).strip("/")
    if not cleaned:
        return f"Projects/{project_slug}"
    return cleaned


class HandoffService:
    """Coordinates end-session handoffs, deterministic note generation, and session termination."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings
        self._projects = ProjectService(conn, settings)
        self._work_items = WorkItemService(conn)
        self._sessions = SessionService(conn)
        self._tasks = TaskService(conn)
        self._worktrees = WorktreeService(conn, settings)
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

    def create_handoff(
        self,
        *,
        project_id: int,
        work_item_id: int | None = None,
        session_id: int | None = None,
        adapter: CodingAgentAdapter | None = None,
        blockers: list[str] | str | None = None,
        next_steps: list[str] | str | None = None,
        findings: list[str] | str | None = None,
        decisions: list[str] | str | None = None,
        custom_notes: str | None = None,
    ) -> HandoffResult:
        project = self._projects.get_project(project_id)

        # 1. Resolve work item if provided
        work_item = self._work_items.get_work_item(work_item_id) if work_item_id is not None else None

        # 2. Resolve target session to end cleanly
        resolved_session_id: int | None = None
        if session_id is not None:
            sess = self._sessions.get_session(session_id)
            if sess.project_id != project_id:
                raise ValidationError(f"Session {session_id} does not belong to project {project_id}.")
            resolved_session_id = sess.id
        elif work_item_id is not None:
            active_coding = self._sessions._repo.get_active_coding_for_work_item(work_item_id)
            if active_coding is not None:
                resolved_session_id = active_coding.id
        else:
            # Check for any active session on the project
            for s in self._sessions.list_sessions(project_id):
                if s.status == SessionStatus.ACTIVE:
                    resolved_session_id = s.id
                    break

        # 3. Gather Git & Worktree Status
        branch_name = project.default_branch
        ahead_commits_count = 0
        is_clean = True
        dirty_files: list[str] = []
        commits_ahead: list[GitCommitSummary] = []
        diff_stat = ""

        try:
            repo_path = self._projects.resolve_project_repo(project)
            if work_item is not None and work_item.branch_name:
                branch_name = work_item.branch_name
                try:
                    review = self._worktrees.inspect_worktree_review(work_item.id)
                    ahead_commits_count = review.ahead_commits
                    is_clean = review.is_clean
                    dirty_files = review.dirty_files
                    diff_stat = review.diff_stat
                    commits_ahead = get_commits_ahead(
                        repo_path, work_item.branch_name, project.default_branch
                    )
                except Exception:
                    pass
            else:
                snap = inspect_git_repo(repo_path)
                if snap.available:
                    branch_name = snap.branch
                    is_clean = not snap.is_dirty
                    dirty_files = snap.dirty_files
                    commits_ahead = snap.recent_commits
        except Exception:
            pass

        # 4. Gather Tasks
        all_tasks = self._tasks.list_tasks(project.id)
        rel_tasks = [
            t
            for t in all_tasks
            if (work_item_id is None or t.work_item_id == work_item_id or t.work_item_id is None)
        ]
        completed_tasks = [t for t in rel_tasks if str(t.status) == "DONE"]
        open_tasks = [t for t in rel_tasks if str(t.status) in ("OPEN", "IN_PROGRESS")]

        # 5. Format Blockers & Next Steps
        clean_blockers = _clean_list_input(blockers)
        clean_next_steps = _clean_list_input(next_steps)
        clean_findings = _clean_list_input(findings)
        clean_decisions = _clean_list_input(decisions)

        # 6. Build Deterministic Markdown Content
        now = datetime.now(timezone.utc)
        now_iso = now.strftime("%Y-%m-%d %H:%M:%S UTC")
        ts_slug = now.strftime("%Y%m%d-%H%M%S")

        item_label = f"#{work_item.id} {work_item.title}" if work_item else project.name
        wt_status_str = "Clean" if is_clean else f"Dirty ({len(dirty_files)} uncommitted files)"

        note_lines = [
            f"# Handoff: {item_label}",
            "",
            f"- **Date**: {now_iso}",
            f"- **Project**: {project.name}",
        ]
        if work_item:
            note_lines.append(f"- **Work Item**: #{work_item.id} {work_item.title} ({work_item.kind}, {work_item.status})")
        note_lines.extend(
            [
                f"- **Branch**: `{branch_name}` (ahead of `{project.default_branch}` by {ahead_commits_count} commits)",
                f"- **Worktree Status**: {wt_status_str}",
                "",
                "## Summary",
                custom_notes.strip() if custom_notes and custom_notes.strip() else f"Session handoff for {item_label}.",
                "",
                f"## Commits Ahead of `{project.default_branch}`",
            ]
        )
        if commits_ahead:
            for c in commits_ahead:
                note_lines.append(f"- `{c.short_sha}` {c.subject}")
        else:
            note_lines.append(f"- No commits ahead of `{project.default_branch}`.")

        if diff_stat:
            note_lines.extend(["", "```text", diff_stat, "```"])

        note_lines.extend(["", "## Completed Tasks"])
        if completed_tasks:
            for ct in completed_tasks:
                note_lines.append(f"- [x] {ct.title}")
        else:
            note_lines.append("- None completed this turn.")

        note_lines.extend(["", "## Open Tasks"])
        if open_tasks:
            for ot in open_tasks:
                note_lines.append(f"- [ ] {ot.title}")
        else:
            note_lines.append("- No open tasks remaining.")

        note_lines.extend(["", "## Blockers"])
        if clean_blockers:
            for b in clean_blockers:
                note_lines.append(f"- {b}")
        else:
            note_lines.append("- None noted.")

        note_lines.extend(["", "## Next Steps"])
        if clean_next_steps:
            for ns in clean_next_steps:
                note_lines.append(f"- {ns}")
        else:
            note_lines.append("- Continue next turn or merge when reviewed.")

        note_content = "\n".join(note_lines) + "\n"

        # 7. Compute Relative Note Path inside Vault
        vault_folder = _extract_relative_vault_folder(project.obsidian_path, project.slug)
        file_slug = slugify(work_item.title if work_item else project.slug)
        note_rel_path = f"{vault_folder}/Handoffs/{ts_slug}-{file_slug}.md"

        # 8. Record Workflow Run
        working_dir = work_item.worktree_path or "" if work_item else ""
        run = self._runs.create_run(
            project_id=project_id,
            work_item_id=work_item_id,
            session_id=resolved_session_id,
            workflow_type=WorkflowType.HANDOFF,
            execution_mode=ExecutionMode.READ_ONLY,
            adapter_name=adapter.name if adapter is not None else "deterministic",
            working_directory=working_dir,
            prompt_text=f"End session handoff for {item_label}",
            start_immediately=True,
        )

        try:
            # Context pack trace
            context_pack = self._packer.pack_context(project_id, work_item_id)
            self._runs.record_trace(run.id, TraceEventType.CONTEXT_PACK, context_pack)

            prompt_tokens: int | None = None
            completion_tokens: int | None = None
            if adapter is not None:
                synth = adapter.execute(
                    AgentRunRequest(
                        project_id=project_id,
                        work_item_id=work_item_id,
                        workflow_type=WorkflowType.HANDOFF,
                        execution_mode=ExecutionMode.READ_ONLY,
                        working_directory=working_dir,
                        prompt_text=run.prompt_text,
                        context_pack=context_pack,
                    )
                )
                prompt_tokens = synth.prompt_tokens
                completion_tokens = synth.completion_tokens
                for msg in synth.assistant_messages:
                    self._runs.record_trace(run.id, TraceEventType.ASSISTANT_TEXT, {"text": msg})
                safe_synth, _ = redact_secrets(synth.summary_text.strip())
                if safe_synth:
                    note_content = f"{note_content.rstrip()}\n\n## Agent Synthesis\n{safe_synth}\n"

            # 9. Create Approval Proposal for Handoff Note
            handoff_approval = self._approvals.propose(
                project_id=project_id,
                work_item_id=work_item_id,
                run_id=run.id,
                proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
                payload={
                    "rel_path": note_rel_path,
                    "content": note_content,
                    "note_type": "handoff",
                    "title": f"Handoff: {item_label}",
                    "expected_sha256": "",
                },
            )
            self._runs.record_trace(
                run.id,
                TraceEventType.PROPOSAL,
                {
                    "approval_id": handoff_approval.id,
                    "proposal_type": str(handoff_approval.proposal_type),
                    "rel_path": note_rel_path,
                },
            )

            # 10. Optional Findings and Decisions proposals
            findings_approval: Approval | None = None
            if clean_findings:
                findings_text = "\n".join(f"- {f}" for f in clean_findings)
                findings_content = f"# Findings: {item_label}\n\nDate: {now_iso}\n\n{findings_text}\n"
                findings_rel_path = f"{vault_folder}/Findings.md"
                findings_approval = self._approvals.propose(
                    project_id=project_id,
                    work_item_id=work_item_id,
                    run_id=run.id,
                    proposal_type=ProposalType.APPEND_OBSIDIAN_NOTE,
                    payload={
                        "rel_path": findings_rel_path,
                        "content": findings_content,
                        "note_type": "finding",
                        "title": f"Findings: {item_label}",
                    },
                )

            decisions_approval: Approval | None = None
            if clean_decisions:
                decisions_text = "\n".join(f"- {d}" for d in clean_decisions)
                decisions_content = f"# Decisions: {item_label}\n\nDate: {now_iso}\n\n{decisions_text}\n"
                decisions_rel_path = f"{vault_folder}/Decisions.md"
                decisions_approval = self._approvals.propose(
                    project_id=project_id,
                    work_item_id=work_item_id,
                    run_id=run.id,
                    proposal_type=ProposalType.APPEND_OBSIDIAN_NOTE,
                    payload={
                        "rel_path": decisions_rel_path,
                        "content": decisions_content,
                        "note_type": "decision",
                        "title": f"Decisions: {item_label}",
                    },
                )

            # 11. Cleanly end active session
            if resolved_session_id is not None:
                sess = self._sessions.get_session(resolved_session_id)
                if sess.status != SessionStatus.ENDED:
                    self._sessions.end_session(sess.id)

            # 12. Finalize Run
            summary_msg = f"Generated handoff proposal for {item_label} -> {note_rel_path}"
            self._runs._repo.finalize(
                run.id,
                status=RunStatus.COMPLETED,
                summary_text=summary_msg,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                duration_ms=0,
            )

            return HandoffResult(
                project_id=project_id,
                work_item_id=work_item_id,
                session_id=resolved_session_id,
                run_id=run.id,
                handoff_approval=handoff_approval,
                findings_approval=findings_approval,
                decisions_approval=decisions_approval,
                note_rel_path=note_rel_path,
                note_content=note_content,
            )
        except Exception as exc:
            err_msg, _ = redact_secrets(str(exc))
            self._runs.record_trace(run.id, TraceEventType.ERROR, {"error": err_msg})
            self._runs._repo.finalize(
                run.id,
                status=RunStatus.FAILED,
                duration_ms=0,
                error_message=err_msg,
            )
            raise

    def sync_approved_handoff_to_repo(self, approval_id: int) -> Path:
        """Write an approved handoff note into the project's repository under docs/handoffs/."""
        ap = self._approvals.get_approval(approval_id)
        if ap.status != "APPROVED":
            raise ValidationError(f"Approval {approval_id} is not APPROVED.")
        payload = json.loads(ap.payload_json)
        content = payload.get("content", "")
        rel_path = payload.get("rel_path", "")
        filename = Path(rel_path).name or f"handoff-{ap.id}.md"

        project = self._projects.get_project(ap.project_id)
        repo_path = self._projects.resolve_project_repo(project)
        target_dir = repo_path / "docs" / "handoffs"
        target_dir.mkdir(parents=True, exist_ok=True)
        target_file = target_dir / filename
        target_file.write_text(content, encoding="utf-8")
        return target_file
