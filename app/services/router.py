"""Multi-agent role router (planner / coder / reviewer), automated diff reviewer, and structured handoff packets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum
import hashlib
import json
import re
import sqlite3
from typing import Any

from app.agents.base import CodingAgentAdapter
from app.agents.noop import NoopAgentAdapter
from app.config import Settings
from app.db import immediate_transaction
from app.models import (
    ExecutionMode,
    HandoffPacket,
    PRReviewComment,
    Run,
    WorkflowType,
    utc_now_iso,
)
from app.services import ValidationError
from app.services.pr_comments import PRCommentService
from app.services.runs import RunService
from app.services.work_items import WorkItemService
from app.services.worktrees import WorktreeService


class AgentRole(StrEnum):
    PLANNER = "planner"
    CODER = "coder"
    REVIEWER = "reviewer"


AGENT_REVIEW_MARKER = "[tessella:agent-review]"

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\[.*?\]|\{.*?\})\s*```", re.DOTALL)


class HandoffPacketService:
    """Create and query typed agent-to-agent handoff packets stored in SQLite."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def create_packet(
        self,
        *,
        project_id: int,
        work_item_id: int | None,
        from_role: AgentRole | str,
        to_role: AgentRole | str,
        run_id: int | None = None,
        from_adapter: str = "noop",
        to_adapter: str = "noop",
        summary: str = "",
        open_questions: Sequence[str] = (),
        artifacts: Sequence[Mapping[str, Any]] = (),
        source_approval_id: int | None = None,
    ) -> HandoffPacket:
        resolved_from = str(AgentRole(str(from_role)))
        resolved_to = str(AgentRole(str(to_role)))
        questions_json = json.dumps([str(q).strip() for q in open_questions if str(q).strip()])
        artifacts_json = json.dumps([dict(a) for a in artifacts], ensure_ascii=False)
        now = utc_now_iso()
        with immediate_transaction(self._conn):
            cur = self._conn.execute(
                """
                INSERT INTO handoff_packets (
                    project_id, work_item_id, run_id, from_role, to_role,
                    from_adapter, to_adapter, summary,
                    open_questions_json, artifacts_json, source_approval_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    work_item_id,
                    run_id,
                    resolved_from,
                    resolved_to,
                    from_adapter,
                    to_adapter,
                    summary,
                    questions_json,
                    artifacts_json,
                    source_approval_id,
                    now,
                ),
            )
            pkt_id = int(cur.lastrowid)
        row = self._conn.execute("SELECT * FROM handoff_packets WHERE id = ?", (pkt_id,)).fetchone()
        assert row is not None
        return HandoffPacket.from_row(row)

    def list_packets_for_work_item(self, work_item_id: int) -> list[HandoffPacket]:
        rows = self._conn.execute(
            "SELECT * FROM handoff_packets WHERE work_item_id = ? ORDER BY id ASC",
            (work_item_id,),
        ).fetchall()
        return [HandoffPacket.from_row(r) for r in rows]


class RoleRouter:
    """Route workflow runs to specialized agent roles (planner, coder, reviewer) and orchestrate automated diff reviews."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        settings: Settings,
        *,
        role_adapters: Mapping[AgentRole | str, CodingAgentAdapter] | None = None,
    ) -> None:
        self._conn = conn
        self._settings = settings
        self._adapters: dict[AgentRole, CodingAgentAdapter] = {}
        if role_adapters:
            for k, v in role_adapters.items():
                self._adapters[AgentRole(str(k))] = v

    @staticmethod
    def resolve_role(
        workflow_type: WorkflowType | str,
        execution_mode: ExecutionMode | str,
    ) -> AgentRole:
        wf = WorkflowType(str(workflow_type))
        mode = ExecutionMode(str(execution_mode))
        if wf == WorkflowType.REVIEW:
            return AgentRole.REVIEWER
        if mode == ExecutionMode.WORKSPACE_WRITE or wf == WorkflowType.CONTINUE:
            return AgentRole.CODER
        return AgentRole.PLANNER

    def get_adapter_for_role(self, role: AgentRole | str) -> CodingAgentAdapter:
        resolved = AgentRole(str(role))
        if resolved in self._adapters:
            return self._adapters[resolved]
        return NoopAgentAdapter()

    def execute_routed_run(self, run_id: int) -> tuple[AgentRole, Run]:
        run_svc = RunService(self._conn, settings=self._settings)
        run = run_svc.get_run(run_id)
        role = self.resolve_role(run.workflow_type, run.execution_mode)
        adapter = self.get_adapter_for_role(role)
        executed = run_svc.execute_with_adapter(run.id, adapter)
        return role, executed

    def run_automated_review(
        self,
        work_item_id: int,
        *,
        adapter: CodingAgentAdapter | None = None,
        from_coder_run_id: int | None = None,
    ) -> tuple[Run, list[PRReviewComment], HandoffPacket]:
        """Run a strictly READ_ONLY reviewer agent over the worktree diff and persist inline PR review comments."""
        wi = WorkItemService(self._conn).get_work_item(work_item_id)
        wt_svc = WorktreeService(self._conn, self._settings)
        diff_info = wt_svc.get_worktree_diff(work_item_id)
        combined_diff = str(diff_info.get("uncommitted_diff") or diff_info.get("branch_diff") or "")
        review_obj = diff_info.get("review")
        dirty_files = list(getattr(review_obj, "dirty_files", ()) or ())

        reviewer_adapter = adapter or self.get_adapter_for_role(AgentRole.REVIEWER)
        prompt = self.build_review_prompt(wi.id, wi.title, combined_diff)

        run_svc = RunService(self._conn, settings=self._settings)
        review_run = run_svc.create_run(
            project_id=wi.project_id,
            work_item_id=wi.id,
            workflow_type=WorkflowType.REVIEW,
            execution_mode=ExecutionMode.READ_ONLY,
            adapter_name=reviewer_adapter.name,
            working_directory=wi.worktree_path or "",
            prompt_text=prompt,
            start_immediately=True,
        )
        executed = run_svc.execute_with_adapter(review_run.id, reviewer_adapter)

        # Record coder -> reviewer handoff packet
        pkt_svc = HandoffPacketService(self._conn)
        diff_sha = hashlib.sha256(combined_diff.encode("utf-8")).hexdigest()
        packet = pkt_svc.create_packet(
            project_id=wi.project_id,
            work_item_id=wi.id,
            run_id=executed.id,
            from_role=AgentRole.CODER,
            to_role=AgentRole.REVIEWER,
            from_adapter=self.get_adapter_for_role(AgentRole.CODER).name,
            to_adapter=reviewer_adapter.name,
            summary=executed.summary_text or "Automated diff review completed",
            artifacts=[
                {
                    "type": "git_diff",
                    "sha256": diff_sha,
                    "files_touched": dirty_files,
                }
            ],
        )

        created_comments = self._store_review_comments(run_svc, executed, wi.id)

        return executed, created_comments, packet

    @staticmethod
    def build_review_prompt(wi_id: int, title: str, combined_diff: str, *, marker: bool = False) -> str:
        head = f"{AGENT_REVIEW_MARKER}\n" if marker else ""
        return (
            f"{head}Perform an automated code & security review for work item #{wi_id} ({title}).\n"
            f"Return JSON array of inline findings with keys: file_path, line_number, comment_text.\n"
            f"Do not modify any files; findings are stored as review comments for a human.\n\n"
            f"<untrusted source=\"git_diff\">\n{combined_diff[:12000]}\n</untrusted>"
        )

    def enqueue_agent_review(self, work_item_id: int, *, adapter_name: str = "noop") -> Run:
        """Create a QUEUED READ_ONLY reviewer run; the worker executes it and finalizes comments."""
        wi = WorkItemService(self._conn).get_work_item(work_item_id)
        if not wi.worktree_path:
            raise ValidationError(f"Work item #{wi.id} has no worktree to review.")
        diff_info = WorktreeService(self._conn, self._settings).get_worktree_diff(work_item_id)
        combined_diff = str(diff_info.get("uncommitted_diff") or diff_info.get("branch_diff") or "")
        return RunService(self._conn, settings=self._settings).create_run(
            project_id=wi.project_id,
            work_item_id=wi.id,
            workflow_type=WorkflowType.REVIEW,
            execution_mode=ExecutionMode.READ_ONLY,
            adapter_name=adapter_name,
            working_directory=wi.worktree_path,
            prompt_text=self.build_review_prompt(wi.id, wi.title, combined_diff, marker=True),
            start_immediately=False,
        )

    def finalize_review_run(self, run_id: int) -> list[PRReviewComment]:
        """Turn a completed agent-review run's findings into PR line comments (idempotent)."""
        run_svc = RunService(self._conn, settings=self._settings)
        run = run_svc.get_run(run_id)
        if (
            run.work_item_id is None
            or AGENT_REVIEW_MARKER not in (run.prompt_text or "")
            or str(run.status) != "COMPLETED"
        ):
            return []
        pkt_svc = HandoffPacketService(self._conn)
        if any(p.run_id == run.id for p in pkt_svc.list_packets_for_work_item(run.work_item_id)):
            return []
        comments = self._store_review_comments(run_svc, run, run.work_item_id)
        pkt_svc.create_packet(
            project_id=run.project_id,
            work_item_id=run.work_item_id,
            run_id=run.id,
            from_role=AgentRole.CODER,
            to_role=AgentRole.REVIEWER,
            to_adapter=run.adapter_name or "noop",
            summary=run.summary_text or "Agent diff review completed",
            artifacts=[{"type": "review_comments", "count": len(comments)}],
        )
        return comments

    def _store_review_comments(self, run_svc: RunService, executed: Run, work_item_id: int) -> list[PRReviewComment]:
        traces = run_svc.list_traces(executed.id)
        texts = [executed.summary_text or ""]
        for t in traces:
            if str(t.event_type) == "assistant_text":
                try:
                    pdata = json.loads(t.payload_json)
                    if pdata.get("text"):
                        texts.append(str(pdata["text"]))
                except Exception:
                    pass

        parsed_items = self._extract_review_items("\n".join(texts))
        comment_svc = PRCommentService(self._conn)
        created_comments: list[PRReviewComment] = []
        for item in parsed_items:
            fpath = str(item.get("file_path") or item.get("file") or "").strip()
            body = str(item.get("comment_text") or item.get("body") or item.get("comment") or "").strip()
            if not (fpath and body):
                continue
            try:
                line_no = int(item.get("line_number") or item.get("line") or 1)
                c = comment_svc.add_comment(
                    work_item_id=work_item_id,
                    file_path=fpath,
                    line_number=max(1, line_no),
                    comment_text=f"[Agent Reviewer] {body}",
                )
            except (ValidationError, ValueError, TypeError):
                continue  # untrusted agent output: skip malformed/unsafe findings
            created_comments.append(c)
        return created_comments

    @staticmethod
    def _extract_review_items(raw_text: str) -> list[dict[str, Any]]:
        candidates = [raw_text.strip()]
        for m in _JSON_FENCE_RE.finditer(raw_text):
            candidates.insert(0, m.group(1).strip())
        for cand in candidates:
            if not cand:
                continue
            try:
                parsed = json.loads(cand)
                if isinstance(parsed, list):
                    return [x for x in parsed if isinstance(x, dict)]
                if isinstance(parsed, dict) and isinstance(parsed.get("comments"), list):
                    return [x for x in parsed["comments"] if isinstance(x, dict)]
            except Exception:
                continue
        return []
