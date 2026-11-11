"""Deterministic documentation proposals for a work item that reaches READY_FOR_REVIEW.

Nothing here calls an LLM. When a work item enters review, Tessella proposes (through the normal
approval gate, linked to the work item):

* an episodic note ``<project folder>/Episodes/<date>-wi-<id>-<slug>.md`` built from the database and git;
* refreshed project notes (Overview / Decisions / Findings) from a scan of the work item's worktree,
  plus a short stub for a vault note the scanner no longer produces (files are never deleted).

Proposals are idempotent: re-entering review refreshes the still-PENDING proposal instead of adding
a duplicate. When the project enables ``auto_approve_generated_notes`` these deterministic proposals
(and only these) are approved by the system through ``ApprovalService.approve`` - same atomic write,
path jail and SHA-256 drift check as a human approval. Agent-written proposals are never auto-approved.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3

from app.config import Settings
from app.models import (
    ActorType,
    Approval,
    ApprovalStatus,
    ExecutionMode,
    Project,
    ProposalType,
    WorkItem,
    WorkflowType,
    WorkItemEventType,
    WorkItemStatus,
)
from app.security import redact_secrets
from app.services import ConflictError, ValidationError
from app.services.approvals import ApprovalService
from app.services.git_info import run_git, validate_git_ref
from app.services.note_freshness import (
    GENERATED_SOURCE,
    SCAN_SOURCE,
    is_machine_generated,
    is_stub,
    latest_scan_notes,
    normalize_body,
    with_frontmatter,
)
from app.services.obsidian import validate_relative_markdown_path
from app.services.projects import ProjectService
from app.services.work_items import WorkItemService

log = logging.getLogger(__name__)

NOTE_PROPOSAL_TYPES = (str(ProposalType.WRITE_OBSIDIAN_NOTE), str(ProposalType.APPEND_OBSIDIAN_NOTE))
SUMMARY_MARKER = "[tessella:doc-summary]"
AUTO_APPROVE_NOTE = "[system] auto-approved: project setting"
ORIGIN_EPISODE = GENERATED_SOURCE
ORIGIN_SCAN = SCAN_SOURCE
_MAX_FILES_LISTED = 60
_MAX_SECTION_LINE = 240


@dataclass(frozen=True, slots=True)
class NoteApproveResult:
    approved: list[Approval] = field(default_factory=list)
    failed: list[tuple[Approval, str]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Candidate:
    rel_path: str
    content: str
    note_type: str
    title: str
    origin: str


def _one_line(text: str, limit: int = _MAX_SECTION_LINE) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _sha_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def on_entered_review(conn: sqlite3.Connection, settings: Settings, work_item_id: int) -> list[Approval]:
    """Best-effort hook for the two places a work item enters READY_FOR_REVIEW.

    Documentation is a convenience: it must never block or fail the status transition.
    """
    try:
        return DocumentationService(conn, settings).propose_for_work_item(work_item_id)
    except Exception:  # noqa: BLE001 - never break the transition
        log.warning("documentation proposals failed for work item %s", work_item_id, exc_info=True)
        return []


class DocumentationService:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings
        self._projects = ProjectService(conn, settings)
        self._wis = WorkItemService(conn)
        self._approvals = ApprovalService(
            conn,
            max_payload_bytes=settings.trace_payload_max_bytes,
            vault_root=settings.vault_root,
        )

    # -- queries ----------------------------------------------------------------------
    def pending_notes(self, work_item_id: int) -> list[Approval]:
        rows = self._conn.execute(
            "SELECT * FROM approvals WHERE work_item_id = ? AND status = 'PENDING' "
            "AND proposal_type IN (?, ?) ORDER BY id ASC",
            (work_item_id, *NOTE_PROPOSAL_TYPES),
        ).fetchall()
        return [Approval.from_row(r) for r in rows]

    def auto_written_notes(self, work_item_id: int) -> list[Approval]:
        rows = self._conn.execute(
            "SELECT * FROM approvals WHERE work_item_id = ? AND status = 'APPROVED' "
            "AND proposal_type IN (?, ?) AND reviewer_note LIKE '[system] auto-approved%' ORDER BY id ASC",
            (work_item_id, *NOTE_PROPOSAL_TYPES),
        ).fetchall()
        return [Approval.from_row(r) for r in rows]

    # -- optional agent summary (never automatic, never auto-approved) ----------------------
    def summary_rel_path(self, wi: WorkItem) -> str:
        project = self._projects.get_project(wi.project_id)
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return f"{self._obsidian_prefix(project)}/Episodes/{day}-wi-{wi.id}-{wi.slug or 'work-item'}-summary.md"

    def enqueue_agent_summary(self, work_item_id: int, *, adapter_name: str = "noop"):
        """Queue a READ_ONLY run asking the project's adapter to propose an agent-written change summary.

        The adapter may only create a PENDING proposal (``propose_obsidian_note``); that proposal
        carries the run id, so it is labelled agent-written and is never auto-approved.
        """
        from app.services.runs import RunService

        wi = self._wis.get_work_item(work_item_id)
        if wi.status not in (WorkItemStatus.READY_FOR_REVIEW, WorkItemStatus.DONE):
            raise ValidationError(
                f"Work item #{wi.id} is {wi.status}; a change summary is drafted once it is in review."
            )
        active = self._conn.execute(
            "SELECT 1 FROM runs WHERE work_item_id = ? AND status IN ('QUEUED', 'RUNNING') "
            "AND prompt_text LIKE ? LIMIT 1",
            (wi.id, f"%{SUMMARY_MARKER}%"),
        ).fetchone()
        if active:
            raise ConflictError(f"A change-summary run for work item #{wi.id} is already queued or running.")
        rel = self.summary_rel_path(wi)
        prompt = (
            f"{SUMMARY_MARKER}\n"
            f"Draft a change summary for work item #{wi.id}: {wi.title}\n\n"
            f"Goal: {(wi.description or wi.title).strip()}\n"
            f"Branch: {wi.branch_name or 'N/A'}\n\n"
            "Inspect the branch (read-only) and explain what changed and why, and which decisions were made. "
            "Do not modify any files. Then call the `propose_obsidian_note` tool exactly once with "
            f"rel_path `{rel}`, a short title, and the markdown summary as content. "
            "A human reviews and approves the note; you cannot write to the vault directly."
        )
        return RunService(self._conn, settings=self._settings).create_run(
            project_id=wi.project_id,
            work_item_id=wi.id,
            workflow_type=WorkflowType.ASK,
            execution_mode=ExecutionMode.READ_ONLY,
            adapter_name=adapter_name,
            working_directory=wi.worktree_path or "",
            prompt_text=prompt,
            start_immediately=False,
        )

    # -- approve all ------------------------------------------------------------------
    def approve_all_notes(self, work_item_id: int) -> NoteApproveResult:
        """Approve every PENDING note proposal of the work item (plans are never included).

        Each approval goes through ``ApprovalService.approve`` (exactly-once claim, path jail,
        SHA-256 drift check); a failing note stays PENDING and is reported, the rest continue.
        """
        approved: list[Approval] = []
        failed: list[tuple[Approval, str]] = []
        for ap in self.pending_notes(work_item_id):
            try:
                approved.append(
                    self._approvals.approve(ap.id, reviewer_note="approved via Approve all notes")
                )
            except Exception as exc:  # noqa: BLE001 - report per note, keep going
                failed.append((ap, str(exc) or exc.__class__.__name__))
        return NoteApproveResult(approved=approved, failed=failed)

    # -- proposals --------------------------------------------------------------------
    def propose_for_work_item(self, work_item_id: int) -> list[Approval]:
        if self._settings.vault_root is None:
            return []
        wi = self._wis.get_work_item(work_item_id)
        project = self._projects.get_project(wi.project_id)
        prefix = self._obsidian_prefix(project)

        candidates: list[_Candidate] = []
        try:
            candidates.append(self._episode_candidate(wi, project, prefix))
        except Exception:  # noqa: BLE001
            log.warning("episodic note build failed for work item %s", work_item_id, exc_info=True)
        try:
            candidates.extend(self._project_note_candidates(wi, project, prefix))
        except Exception:  # noqa: BLE001
            log.warning("project note refresh failed for work item %s", work_item_id, exc_info=True)

        results: list[Approval] = []
        for cand in candidates:
            try:
                ap = self._upsert(wi, project, cand)
            except ValidationError:
                log.warning("documentation proposal rejected for %s", cand.rel_path, exc_info=True)
                continue
            if ap is None:
                continue
            if project.auto_approve_generated_notes and ap.status == ApprovalStatus.PENDING:
                ap = self._auto_approve(wi, ap)
            results.append(ap)
        return results

    def _obsidian_prefix(self, project: Project) -> str:
        raw = project.obsidian_path.strip() or f"Projects/{project.name}"
        if raw.startswith(("$VAULT_ROOT", "${VAULT_ROOT}")):
            resolved = self._settings.resolve_obsidian_folder(raw)
            assert self._settings.vault_root is not None
            if resolved is not None:
                raw = resolved.relative_to(self._settings.vault_root.expanduser().resolve()).as_posix()
        return raw.replace("\\", "/").strip("/")

    def _vault_file(self, rel_path: str) -> Path:
        assert self._settings.vault_root is not None
        return (self._settings.vault_root.expanduser().resolve() / rel_path).resolve()

    def _upsert(self, wi: WorkItem, project: Project, cand: _Candidate) -> Approval | None:
        rel = validate_relative_markdown_path(cand.rel_path)
        target = self._vault_file(rel)
        exists = target.exists() and target.is_file()
        existing_text = target.read_text(encoding="utf-8", errors="replace") if exists else ""
        if exists:
            if is_stub(cand.content) and is_stub(existing_text):
                return None
            if normalize_body(existing_text) == normalize_body(cand.content):
                return None  # vault already has exactly this body

        content = self._fit(cand.content)
        payload = {
            "rel_path": rel,
            "content": content,
            "expected_sha256": _sha_of(target) if exists else "",
            "note_type": cand.note_type,
            "title": cand.title,
            "origin": cand.origin,
        }
        pending = self._pending_for_path(project.id, rel)
        if pending is not None:
            if pending.run_id is not None:
                return None  # an agent-written proposal for this path is waiting: never overwrite it
            refreshed = self._approvals.refresh_pending_payload(
                pending.id, payload, work_item_id=wi.id
            )
            if refreshed is not None:
                return refreshed
        return self._approvals.propose(
            project_id=project.id,
            proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
            payload=payload,
            work_item_id=wi.id,
        )

    def _pending_for_path(self, project_id: int, rel_path: str) -> Approval | None:
        found: Approval | None = None
        for ap in self._approvals.list_approvals(project_id, status=ApprovalStatus.PENDING):
            if str(ap.proposal_type) not in NOTE_PROPOSAL_TYPES:
                continue
            try:
                p = json.loads(ap.payload_json)
            except (TypeError, ValueError):
                continue
            if isinstance(p, dict) and p.get("rel_path") == rel_path:
                if found is None or ap.id > found.id:
                    found = ap
        return found

    def _fit(self, content: str) -> str:
        """Truncate so the JSON payload stays under the approval size cap."""
        budget = max(2_000, self._settings.trace_payload_max_bytes - 1_500)
        marker = "\n\n*(Truncated to fit the approval size limit.)*\n"

        def fits(s: str) -> bool:
            return len(json.dumps(s, ensure_ascii=False).encode("utf-8")) <= budget

        if fits(content):
            return content
        text = content
        while True:
            text = text[: int(len(text) * 0.9)]
            candidate = text.rstrip() + marker
            if fits(candidate) or len(text) < 200:
                return candidate

    def _auto_approve(self, wi: WorkItem, ap: Approval) -> Approval:
        """Approve a Tessella-generated proposal on behalf of the project setting (never agent notes)."""
        try:
            payload = json.loads(ap.payload_json)
        except (TypeError, ValueError):
            return ap
        if ap.run_id is not None or payload.get("origin") not in (ORIGIN_EPISODE, ORIGIN_SCAN):
            return ap
        target = self._vault_file(str(payload.get("rel_path", "")))
        if target.exists() and target.is_file():
            current = target.read_text(encoding="utf-8", errors="replace")
            if not is_machine_generated(current):
                return ap  # a human-curated note: the standing approval does not cover overwriting it
        try:
            done = self._approvals.approve(ap.id, reviewer_note=AUTO_APPROVE_NOTE)
        except Exception as exc:  # noqa: BLE001 - drift/jail failure leaves the proposal pending
            log.warning("auto-approve of approval %s failed: %s", ap.id, exc)
            return ap
        try:
            self._wis._repo.append_event(
                work_item_id=wi.id,
                event_type=WorkItemEventType.UPDATED,
                actor=ActorType.SYSTEM,
                detail={
                    "documentation": "auto-written",
                    "approval_id": ap.id,
                    "rel_path": payload.get("rel_path"),
                    "reason": "auto-approved: project setting",
                },
            )
        except Exception:  # noqa: BLE001
            pass
        return done

    # -- project note refresh -----------------------------------------------------------
    def _project_note_candidates(self, wi: WorkItem, project: Project, prefix: str) -> list[_Candidate]:
        repo_path = self._projects.resolve_project_repo(project)
        scan_dir = repo_path
        if wi.worktree_path and Path(wi.worktree_path).is_dir():
            scan_dir = Path(wi.worktree_path)
        notes = latest_scan_notes(scan_dir, project.name, str(repo_path.resolve()))
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        kinds = {"Overview.md": "overview", "Decisions.md": "decision", "Findings.md": "finding"}
        out: list[_Candidate] = []
        for name, note_type in kinds.items():
            rel = f"{prefix}/{name}"
            stem = name[:-3]
            if name in notes:
                out.append(
                    _Candidate(
                        rel_path=rel,
                        content=with_frontmatter(notes[name], source=SCAN_SOURCE),
                        note_type=note_type,
                        title=f"{project.name} — {stem}",
                        origin=ORIGIN_SCAN,
                    )
                )
            elif self._vault_file(rel).is_file():
                stub = f"# {project.name} — {stem}\n\nNo {stem.lower()} detected by the latest scan ({today}).\n"
                out.append(
                    _Candidate(
                        rel_path=rel,
                        content=with_frontmatter(stub, source=SCAN_SOURCE),
                        note_type=note_type,
                        title=f"{project.name} — {stem}",
                        origin=ORIGIN_SCAN,
                    )
                )
        return out

    # -- episodic note --------------------------------------------------------------------
    def _episode_rel_path(self, wi: WorkItem, prefix: str) -> str:
        pattern = re.compile(rf"/Episodes/\d{{4}}-\d{{2}}-\d{{2}}-wi-{wi.id}-[^/]*\.md$")
        rows = self._conn.execute(
            "SELECT payload_json FROM approvals WHERE work_item_id = ? AND status != 'REJECTED' "
            "AND proposal_type = ? ORDER BY id DESC",
            (wi.id, str(ProposalType.WRITE_OBSIDIAN_NOTE)),
        ).fetchall()
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
                rel = str(payload.get("rel_path", ""))
            except (TypeError, ValueError, AttributeError):
                continue
            if payload.get("origin") == ORIGIN_EPISODE and pattern.search("/" + rel):
                return rel
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        slug = wi.slug or "work-item"
        return f"{prefix}/Episodes/{day}-wi-{wi.id}-{slug}.md"

    def _episode_candidate(self, wi: WorkItem, project: Project, prefix: str) -> _Candidate:
        body = self.build_episode_body(wi, project)
        generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        content = with_frontmatter(
            body,
            source=GENERATED_SOURCE,
            work_item=str(wi.id),
            generated_at=generated_at,
        )
        return _Candidate(
            rel_path=self._episode_rel_path(wi, prefix),
            content=redact_secrets(content)[0],
            note_type="general",
            title=f"Episode: {wi.title}",
            origin=ORIGIN_EPISODE,
        )

    def build_episode_body(self, wi: WorkItem, project: Project) -> str:
        """Markdown body (no frontmatter) assembled from the database and read-only git queries."""
        repo_path = self._projects.resolve_project_repo(project)
        branch = wi.branch_name or ""
        default = project.default_branch
        lines: list[str] = [
            f"# Episode: {wi.title}",
            "",
            f"- **Work item**: #{wi.id}",
            f"- **Kind**: `{wi.kind}`",
            f"- **Status**: `{wi.status}`",
            f"- **Branch**: `{branch or 'N/A'}` (base `{default}`)",
            "",
            "## Goal",
            (wi.description or "").strip() or wi.title,
            "",
        ]

        # status timeline
        lines.append("## Status timeline")
        events = [e for e in self._wis.list_events(wi.id) if e.event_type == WorkItemEventType.STATUS_CHANGED]
        if events:
            for ev in events:
                try:
                    reason = str(json.loads(ev.detail_json or "{}").get("reason", ""))
                except (TypeError, ValueError):
                    reason = ""
                arrow = f"{ev.from_status or '-'} → {ev.to_status or '-'}"
                lines.append(
                    f"- {ev.created_at}: {arrow} ({ev.actor})" + (f" — {_one_line(reason)}" if reason else "")
                )
        else:
            lines.append("- (no status events recorded)")
        lines.append("")

        # git: commits ahead of default
        commit_by_task: dict[int, tuple[str, str]] = {}
        reverted: dict[int, tuple[str, str]] = {}
        other_commits: list[tuple[str, str]] = []
        files: list[tuple[str, str, str]] = []
        git_ok = False
        if branch:
            try:
                validate_git_ref(branch)
                validate_git_ref(default)
                log_res = run_git(repo_path, ["log", "--format=%h%x09%s", f"{default}..{branch}"])
                if log_res.returncode == 0:
                    git_ok = True
                    for line in log_res.stdout.splitlines():
                        sha, _, subject = line.partition("\t")
                        m = re.match(r'^(Revert ")?Task #(\d+): ', subject)
                        if not m:
                            other_commits.append((sha, subject))
                        elif m.group(1):
                            reverted.setdefault(int(m.group(2)), (sha, subject))
                        else:
                            commit_by_task.setdefault(int(m.group(2)), (sha, subject))
                num = run_git(repo_path, ["diff", "--numstat", f"{default}..{branch}"])
                if num.returncode == 0:
                    for line in num.stdout.splitlines():
                        parts = line.split("\t")
                        if len(parts) == 3:
                            files.append((parts[2], parts[0], parts[1]))
            except Exception:  # noqa: BLE001 - git facts are best effort
                git_ok = False

        # steps
        tasks = self._conn.execute(
            "SELECT id, title, status FROM tasks WHERE work_item_id = ? ORDER BY id ASC", (wi.id,)
        ).fetchall()
        lines.append("## Steps")
        problems: list[str] = []
        if tasks:
            for idx, t in enumerate(tasks, start=1):
                tid = int(t["id"])
                commit = commit_by_task.get(tid)
                rev = reverted.get(tid)
                suffix = ""
                if commit:
                    suffix = f" — `{commit[0]}` {_one_line(commit[1].split(': ', 1)[-1])}"
                if rev:
                    suffix += f" (reverted by `{rev[0]}`)"
                    problems.append(f"Step {idx} ({_one_line(t['title'], 80)}) was reverted (`{rev[0]}`).")
                lines.append(f"{idx}. [{t['status']}] {_one_line(t['title'])}{suffix}")
                run = self._conn.execute(
                    "SELECT id, status, error_message FROM runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                    (tid,),
                ).fetchone()
                err = str(run["error_message"] or "").strip() if run else ""
                if run and str(run["status"]) == "FAILED" and err:
                    kind = "tests failed" if err.startswith("Tests failed after step") else "failed"
                    problems.append(f"Step {idx} {kind} (run #{run['id']}): {_one_line(err, 300)}")
        else:
            lines.append("- (single-step execution; no plan steps)")
        if other_commits:
            lines.append("")
            lines.append("Other commits on the branch:")
            for sha, subj in other_commits[:15]:
                lines.append(f"- `{sha}` {_one_line(subj)}")
        lines.append("")

        lines.append("## Reverted, failed or test-failed steps")
        lines.extend([f"- {p}" for p in problems] or ["- None."])
        lines.append("")

        # files
        lines.append("## Files changed")
        if files:
            for path, added, removed in files[:_MAX_FILES_LISTED]:
                lines.append(f"- `{path}` (+{added} / -{removed})")
            if len(files) > _MAX_FILES_LISTED:
                lines.append(f"- … and {len(files) - _MAX_FILES_LISTED} more files")
        else:
            lines.append("- (no file changes detected)" if git_ok else "- (git data unavailable)")
        lines.append("")

        # tests
        lines.append("## Latest test result")
        try:
            from app.services.worktrees import _WORKTREE_TEST_CACHE

            tr = _WORKTREE_TEST_CACHE.get(wi.id)
        except Exception:  # noqa: BLE001
            tr = None
        if tr:
            if tr.get("status") == "setup_error":
                verdict = f"not run — test command error ({_one_line(str(tr.get('reason', '')), 120)})"
            else:
                verdict = "passed" if tr.get("passed") else f"FAILED (exit {tr.get('exit_code')})"
            lines.append(
                f"- {verdict} — `{_one_line(str(tr.get('command', '')), 120)}` at {tr.get('executed_at', 'unknown time')}"
            )
        else:
            lines.append("- No test result recorded in this session.")
        lines.append("")

        # runs
        lines.append("## Runs")
        run_rows = self._conn.execute(
            "SELECT id, workflow_type, execution_mode, status, adapter_name FROM runs "
            "WHERE work_item_id = ? ORDER BY id ASC",
            (wi.id,),
        ).fetchall()
        if run_rows:
            adapters = sorted({str(r["adapter_name"]) for r in run_rows})
            lines.append(f"- Adapters used: {', '.join(f'`{a}`' for a in adapters)}")
            for r in run_rows[:40]:
                lines.append(
                    f"- Run #{r['id']} `{r['workflow_type']}` {r['execution_mode']} {r['status']} (`{r['adapter_name']}`)"
                )
            if len(run_rows) > 40:
                lines.append(f"- … and {len(run_rows) - 40} more runs")
        else:
            lines.append("- (no runs recorded)")
        lines.append("")

        open_comments = self._conn.execute(
            "SELECT COUNT(*) AS n FROM pr_review_comments WHERE work_item_id = ? AND resolved = 0",
            (wi.id,),
        ).fetchone()
        lines.append("## Review")
        lines.append(f"- Open review comments: {int(open_comments['n'])}")
        lines.append("")
        lines.append(
            "_Generated deterministically by Tessella from the database and git; contains no model-written text._"
        )
        return "\n".join(lines).rstrip("\n") + "\n"
