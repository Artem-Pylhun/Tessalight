"""Project registry and current-focus management service."""

from __future__ import annotations

from pathlib import Path
import re
import sqlite3

from app.config import ConfigError, Settings
from app.models import Project, slugify
from app.repositories.projects import ProjectRepository
from app.services import ConflictError, NotFoundError, SecurityViolationError, ValidationError

_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_SAFE_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
SUPPORTED_ADAPTERS = frozenset({"noop", "hermes", "antigravity", "claude_code"})


def normalize_adapter_name(raw_adapter: str | None) -> str:
    cleaned = (raw_adapter or "").strip().lower()
    if not cleaned:
        return "noop"
    if cleaned == "agy":
        return "antigravity"
    if cleaned == "claude":
        return "claude_code"
    return cleaned


class ProjectService:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings
        self._repo = ProjectRepository(conn)
        # Non-fatal problems from the most recent register_project() call.
        self.last_warnings: list[str] = []

    @staticmethod
    def _auto_init_repo(repo: Path, *, project_name: str, branch: str) -> list[str]:
        """Make ``repo`` a git repo with at least one commit; never destructive.

        Returns human-readable warnings (empty on success). Existing repos that
        already have commits are left untouched.
        """
        from app.services.git_info import run_git

        warnings: list[str] = []
        try:
            if repo.exists() and not repo.is_dir():
                return [f"repository path is not a directory: {repo}"]
            repo.mkdir(parents=True, exist_ok=True)

            is_repo = (repo / ".git").exists()
            if is_repo:
                head = run_git(repo, ["rev-parse", "--verify", "HEAD"])
                if head.returncode == 0:
                    return warnings  # already a repo with history: leave it alone
            else:
                res = run_git(repo, ["init", "-b", branch])
                if res.returncode != 0:
                    return [f"git init failed: {(res.stderr or res.stdout).strip()}"]

            has_readme = any(c.name.lower().startswith("readme") for c in repo.iterdir())
            if not has_readme:
                (repo / "README.md").write_text(
                    f"# {project_name}\n\nProject initialized by Tessella.\n",
                    encoding="utf-8",
                )
            add = run_git(repo, ["add", "-A"])
            if add.returncode != 0:
                return [f"git add failed: {(add.stderr or add.stdout).strip()}"]

            ident: list[str] = []
            for key, fallback in (("user.name", "Tessella"), ("user.email", "tessella@localhost")):
                cfg = run_git(repo, ["config", key])
                if cfg.returncode != 0 or not cfg.stdout.strip():
                    ident += ["-c", f"{key}={fallback}"]
            commit = run_git(repo, [*ident, "commit", "-m", "Initial commit"])
            if commit.returncode != 0:
                reason = (commit.stderr or commit.stdout).strip().splitlines()
                warnings.append(
                    "initial commit failed: " + (reason[-1] if reason else f"exit {commit.returncode}")
                )
        except FileNotFoundError:
            warnings.append("initial commit failed: git is not installed or not on PATH")
        except Exception as exc:  # noqa: BLE001 - registration must still succeed
            warnings.append(f"initial commit failed: {exc}")
        return warnings

    def register_project(
        self,
        *,
        name: str,
        repo_path: str,
        alias: str | None = None,
        obsidian_path: str = "",
        preferred_adapter: str = "noop",
        default_branch: str = "main",
        test_command: str = "",
        focus: bool = False,
        auto_init: bool = False,
    ) -> Project:
        clean_name = name.strip()
        if not clean_name:
            raise ValidationError("Project name cannot be empty.")

        clean_branch = default_branch.strip() or "main"
        if not _SAFE_BRANCH_RE.match(clean_branch) or ".." in clean_branch:
            raise ValidationError(f"Invalid default branch name: {clean_branch!r}")

        clean_alias: str | None = None
        if alias is not None and alias.strip():
            clean_alias = alias.strip()
            if not _SAFE_ALIAS_RE.match(clean_alias):
                raise ValidationError(f"Invalid project alias: {clean_alias!r}")

        clean_repo_path = repo_path.strip()
        if not clean_repo_path:
            raise ValidationError("Repository path cannot be empty.")

        try:
            resolved_repo = self._settings.resolve_repo_path(clean_repo_path)
        except ConfigError as exc:
            raise ValidationError(str(exc)) from exc

        clean_obs_path = obsidian_path.strip()
        if clean_obs_path:
            try:
                resolved_obs = self._settings.resolve_obsidian_folder(clean_obs_path)
            except ConfigError as exc:
                raise ValidationError(str(exc)) from exc
            if (
                resolved_obs is not None
                and self._settings.vault_root is not None
                and not resolved_obs.is_relative_to(self._settings.vault_root.resolve())
            ):
                raise SecurityViolationError(
                    "Project Obsidian folder escapes the configured VAULT_ROOT."
                )

        self.last_warnings = []
        if auto_init:
            self.last_warnings.extend(
                self._auto_init_repo(resolved_repo, project_name=clean_name, branch=clean_branch)
            )

        # Auto-initialize Obsidian Vault & Project Folder if vault root is configured
        if auto_init and self._settings.vault_root is not None:
            try:
                v_root = self._settings.vault_root.expanduser().resolve()
                v_root.mkdir(parents=True, exist_ok=True)
                (v_root / ".obsidian").mkdir(parents=True, exist_ok=True)
                obs_proj_rel = clean_obs_path or f"Projects/{clean_name}"
                proj_vault_dir = (v_root / obs_proj_rel).resolve()
                if proj_vault_dir.is_relative_to(v_root):
                    proj_vault_dir.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                self.last_warnings.append(f"vault folder not created: {exc}")

        slug = slugify(clean_name)
        existing_all = self._repo.list_all()
        should_focus = focus or (len(existing_all) == 0)

        try:
            return self._repo.create(
                name=clean_name,
                slug=slug,
                alias=clean_alias,
                repo_path=clean_repo_path,
                obsidian_path=clean_obs_path,
                preferred_adapter=normalize_adapter_name(preferred_adapter),
                default_branch=clean_branch,
                test_command=test_command.strip(),
                is_focused=should_focus,
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                f"Project with duplicate name, slug, or alias already exists: {clean_name!r}"
            ) from exc

    def list_projects(self) -> list[Project]:
        return self._repo.list_all()

    def get_project(self, identifier: str | int) -> Project:
        project = self._repo.get_by_identifier(identifier)
        if project is None:
            raise NotFoundError(f"Project not found: {identifier!r}")
        return project

    def get_focused_project(self) -> Project | None:
        return self._repo.get_focused()

    def focus_project(self, identifier: str | int) -> Project:
        project = self.get_project(identifier)
        focused = self._repo.set_focus(project.id)
        if focused is None:
            raise NotFoundError(f"Project not found: {identifier!r}")
        return focused

    def update_project(
        self,
        identifier: str | int,
        *,
        preferred_adapter: str | None = None,
        obsidian_path: str | None = None,
        default_branch: str | None = None,
        test_command: str | None = None,
        auto_approve_generated_notes: bool | None = None,
    ) -> Project:
        project = self.get_project(identifier)

        norm_adapter: str | None = None
        if preferred_adapter is not None:
            norm_adapter = normalize_adapter_name(preferred_adapter)
            if norm_adapter not in SUPPORTED_ADAPTERS:
                raise ValidationError(
                    f"Unsupported adapter {preferred_adapter!r}; choose from {sorted(SUPPORTED_ADAPTERS)}."
                )

        clean_branch: str | None = None
        if default_branch is not None:
            clean_branch = default_branch.strip() or "main"
            if not _SAFE_BRANCH_RE.match(clean_branch) or ".." in clean_branch:
                raise ValidationError(f"Invalid default branch name: {clean_branch!r}")

        clean_obs: str | None = None
        if obsidian_path is not None:
            clean_obs = obsidian_path.strip()
            if clean_obs:
                try:
                    resolved_obs = self._settings.resolve_obsidian_folder(clean_obs)
                except ConfigError as exc:
                    raise ValidationError(str(exc)) from exc
                if (
                    resolved_obs is not None
                    and self._settings.vault_root is not None
                    and not resolved_obs.is_relative_to(self._settings.vault_root.resolve())
                ):
                    raise SecurityViolationError(
                        "Project Obsidian folder escapes the configured VAULT_ROOT."
                    )

        clean_test = test_command.strip() if test_command is not None else None
        updated = self._repo.update_preferences(
            project.id,
            preferred_adapter=norm_adapter,
            obsidian_path=clean_obs,
            default_branch=clean_branch,
            test_command=clean_test,
            auto_approve_generated_notes=auto_approve_generated_notes,
        )
        if updated is None:
            raise NotFoundError(f"Project not found: {identifier!r}")
        return updated

    def resolve_project_repo(self, project: Project) -> Path:
        try:
            return self._settings.resolve_repo_path(project.repo_path)
        except ConfigError as exc:
            raise ValidationError(str(exc)) from exc

    def seed_obsidian_docs_proposals(self, identifier: str | int) -> list[int]:
        """Scan repository docs/guidelines and queue human-gated Obsidian note proposals."""
        import hashlib

        from app.models import ApprovalStatus, ProposalType
        from app.services.approvals import ApprovalService
        from app.services.obsidian import validate_relative_markdown_path

        project = self.get_project(identifier)
        if self._settings.vault_root is None:
            raise ValidationError("VAULT_ROOT is not configured; cannot propose Obsidian notes.")
        repo_dir = self.resolve_project_repo(project)
        if not repo_dir.exists():
            raise ValidationError(f"Repository path does not exist: {repo_dir}")

        obs_prefix = project.obsidian_path.strip().strip("/\\").replace("\\", "/")
        if not obs_prefix:
            obs_prefix = f"Projects/{project.name}"

        def _read_trunc(paths: list[Path], max_chars: int = 11_500) -> str:
            parts: list[str] = []
            for p in paths:
                if p.exists() and p.is_file():
                    parts.append(p.read_text(encoding="utf-8", errors="replace").strip())
            combined = "\n\n---\n\n".join(s for s in parts if s)
            if len(combined) > max_chars:
                combined = combined[:max_chars].rstrip() + "\n\n*(Truncated for vault summary — see repo docs for full history.)*\n"
            return combined

        overview_body = _read_trunc(
            [repo_dir / "README.md", repo_dir / "docs" / "PROJECT_BRIEF.md", repo_dir / "docs" / "ARCHITECTURE.md"]
        )
        guidelines_body = _read_trunc(
            [repo_dir / "AGENTS.md", repo_dir / "docs" / "ROADMAP.md"]
        )
        decisions_path = repo_dir / "docs" / "DECISIONS.md"
        decisions_body = ""
        if decisions_path.exists():
            raw_dec = decisions_path.read_text(encoding="utf-8", errors="replace").strip()
            if len(raw_dec) > 11_500:
                decisions_body = (
                    "# Architectural Decisions (Recent)\n\n"
                    + raw_dec[-11_000:].lstrip()
                    + "\n"
                )
            else:
                decisions_body = raw_dec

        candidates = [
            (f"{obs_prefix}/Overview.md", "overview", f"{project.name} — Overview & Architecture", overview_body),
            (f"{obs_prefix}/Findings.md", "finding", f"{project.name} — Guidelines & Roadmap", guidelines_body),
            (f"{obs_prefix}/Decisions.md", "decision", f"{project.name} — Architectural Decisions", decisions_body),
        ]

        approvals_svc = ApprovalService(
            self._conn,
            max_payload_bytes=self._settings.trace_payload_max_bytes,
            vault_root=self._settings.vault_root,
        )
        existing_pending = {
            ap.payload_json
            for ap in approvals_svc.list_approvals(project.id, status=ApprovalStatus.PENDING)
        }
        vault_root = self._settings.vault_root.expanduser().resolve()
        created_ids: list[int] = []

        for rel_raw, note_type, title, body in candidates:
            if not body.strip():
                continue
            clean_rel = validate_relative_markdown_path(rel_raw)
            target_file = (vault_root / clean_rel).resolve()
            expected_sha = (
                hashlib.sha256(target_file.read_bytes()).hexdigest()
                if target_file.exists() and target_file.is_file()
                else ""
            )
            if any(f'"{clean_rel}"' in raw_p for raw_p in existing_pending):
                continue
            ap = approvals_svc.propose(
                project_id=project.id,
                proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
                payload={
                    "rel_path": clean_rel,
                    "content": body + ("\n" if not body.endswith("\n") else ""),
                    "expected_sha256": expected_sha,
                    "note_type": note_type,
                    "title": title,
                },
            )
            created_ids.append(ap.id)

        return created_ids

    def scan_and_propose_obsidian_docs(
        self,
        project_id: int,
    ) -> tuple[Any, list[int]]:
        """Run universal codebase scanner on the project repository and propose structured Obsidian notes."""
        import json

        from app.services.scanner import ObsidianNoteGenerator, UniversalScanEngine

        project = self.get_project(project_id)
        repo_path = self.resolve_project_repo(project)
        topology = UniversalScanEngine().scan(repo_path, project.name)

        if self._settings.vault_root is None:
            raise ValidationError("VAULT_ROOT is not configured; cannot propose Obsidian notes.")

        obs_prefix = project.obsidian_path.strip() or f"Projects/{project.name}"
        if obs_prefix.startswith(("$VAULT_ROOT", "${VAULT_ROOT}")):
            resolved_f = self._settings.resolve_obsidian_folder(obs_prefix)
            if resolved_f is not None:
                obs_prefix = resolved_f.relative_to(self._settings.vault_root.expanduser().resolve()).as_posix()

        notes = ObsidianNoteGenerator().generate_notes(topology, obs_prefix)

        from app.models import ApprovalStatus, ProposalType
        from app.services.approvals import ApprovalService
        from app.services.obsidian import validate_relative_markdown_path
        import hashlib

        approvals_svc = ApprovalService(
            self._conn,
            max_payload_bytes=self._settings.trace_payload_max_bytes,
            vault_root=self._settings.vault_root,
        )
        existing_pending_map: dict[str, Any] = {}
        for ap in approvals_svc.list_approvals(project.id, status=ApprovalStatus.PENDING):
            try:
                ap_payload = json.loads(ap.payload_json)
            except (TypeError, ValueError):
                continue
            if isinstance(ap_payload, dict) and ap_payload.get("rel_path"):
                existing_pending_map[str(ap_payload["rel_path"])] = ap

        vault_root = self._settings.vault_root.expanduser().resolve()
        created_ids: list[int] = []

        note_categories = {
            "Overview.md": "overview",
            "Decisions.md": "decision",
            "Findings.md": "finding",
        }

        for rel_raw, body in notes.items():
            clean_rel = validate_relative_markdown_path(rel_raw)
            target_file = (vault_root / clean_rel).resolve()
            expected_sha = (
                hashlib.sha256(target_file.read_bytes()).hexdigest()
                if target_file.exists() and target_file.is_file()
                else ""
            )

            file_stem = Path(clean_rel).name
            cat = note_categories.get(file_stem, "overview")
            payload = {
                "rel_path": clean_rel,
                "content": body,
                "expected_sha256": expected_sha,
                "note_type": cat,
                "title": f"{project.name} — {file_stem[:-3]}",
            }

            if clean_rel in existing_pending_map:
                old_ap = existing_pending_map[clean_rel]
                self._conn.execute(
                    "UPDATE approvals SET payload_json = ? WHERE id = ?",
                    (json.dumps(payload), old_ap.id),
                )
                self._conn.commit()
                created_ids.append(old_ap.id)
                continue

            ap = approvals_svc.propose(
                project_id=project.id,
                proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
                payload=payload,
            )
            created_ids.append(ap.id)

        return topology, created_ids
