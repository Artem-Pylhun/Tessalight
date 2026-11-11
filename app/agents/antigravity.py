"""Google Antigravity CLI (agy) coding agent adapter with runtime MCP plugin injection."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
from typing import Any

from app.agents.base import AgentProposal, AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.agents.hermes import validate_safe_identifier
from app.models import ExecutionMode, ProposalType
from app.security import redact_secrets
from app.services import ValidationError

TESSELLA_ROOT = Path(__file__).resolve().parent.parent.parent
VALID_AGY_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


def _extract_proposals(raw_items: Any) -> list[AgentProposal]:
    if not isinstance(raw_items, list):
        return []
    proposals: list[AgentProposal] = []
    for item in raw_items:
        if isinstance(item, dict) and "proposal_type" in item and "payload" in item:
            try:
                ptype = ProposalType(str(item["proposal_type"]))
                payload = item["payload"]
                if isinstance(payload, dict):
                    proposals.append(AgentProposal(proposal_type=ptype, payload=dict(payload)))
            except ValueError:
                continue
    return proposals


def _extract_embedded_json_directives(text: str) -> tuple[list[AgentProposal], list[str]]:
    """Extract optional structured proposals/questions from fenced JSON blocks if emitted in text."""
    proposals: list[AgentProposal] = []
    questions: list[str] = []
    for match in re.finditer(r"```json\s*(\{.*?\})\s*```", text, flags=re.DOTALL):
        try:
            obj = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        proposals.extend(_extract_proposals(obj.get("proposals")))
        raw_q = obj.get("questions")
        if isinstance(raw_q, list):
            questions.extend(str(q) for q in raw_q if str(q).strip())
        elif isinstance(obj.get("question"), str) and obj["question"].strip():
            questions.append(obj["question"].strip())
    return proposals, questions


def parse_antigravity_output(
    stdout_text: str,
    stderr_text: str = "",
    *,
    fallback_model: str = "antigravity",
    fallback_session_id: str | None = None,
) -> AgentRunResult:
    """Parse Antigravity CLI (--output-format json / stream-json / text) output into AgentRunResult."""
    clean_stdout = stdout_text.strip()
    clean_stderr = stderr_text.strip()

    # 1. Single JSON object (--output-format json)
    if clean_stdout.startswith("{") and clean_stdout.endswith("}") and "\n{" not in clean_stdout:
        try:
            data = json.loads(clean_stdout)
            if isinstance(data, dict):
                if data.get("is_error") is True:
                    err_msg = str(
                        data.get("error")
                        or data.get("result")
                        or data.get("message")
                        or "Antigravity CLI reported an error."
                    )
                    safe_err, _ = redact_secrets(err_msg)
                    raise RuntimeError(f"Antigravity CLI error: {safe_err}")

                structured = data.get("structured_output")
                struct_dict = structured if isinstance(structured, dict) else {}

                raw_text = (
                    data.get("result")
                    or data.get("summary")
                    or data.get("response")
                    or data.get("text")
                    or struct_dict.get("summary")
                    or ""
                )
                summary = str(raw_text).strip() or "Antigravity turn completed."

                raw_msgs = (
                    data.get("assistant_messages")
                    or data.get("messages")
                    or struct_dict.get("messages")
                    or []
                )
                if isinstance(raw_msgs, str):
                    messages = [raw_msgs]
                elif isinstance(raw_msgs, list):
                    messages = [str(m) for m in raw_msgs if str(m).strip()]
                else:
                    messages = []
                if not messages:
                    messages = [summary]

                session_id = (
                    data.get("conversation_id")
                    or data.get("session_id")
                    or data.get("native_session_id")
                    or fallback_session_id
                )

                proposals = _extract_proposals(
                    data.get("proposals") or struct_dict.get("proposals")
                )
                raw_questions = data.get("questions") or struct_dict.get("questions") or []
                questions = [str(q) for q in raw_questions if str(q).strip()]

                if not proposals and not questions and isinstance(raw_text, str):
                    emb_props, emb_qs = _extract_embedded_json_directives(raw_text)
                    proposals.extend(emb_props)
                    questions.extend(emb_qs)

                usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                raw_in_tok = (
                    data.get("prompt_tokens")
                    if data.get("prompt_tokens") is not None
                    else (
                        usage.get("input_tokens")
                        if usage.get("input_tokens") is not None
                        else usage.get("prompt_tokens")
                    )
                )
                raw_out_tok = (
                    data.get("completion_tokens")
                    if data.get("completion_tokens") is not None
                    else (
                        usage.get("output_tokens")
                        if usage.get("output_tokens") is not None
                        else usage.get("completion_tokens")
                    )
                )

                prompt_tokens = int(raw_in_tok) if raw_in_tok is not None else None
                completion_tokens = int(raw_out_tok) if raw_out_tok is not None else None
                model_name = str(
                    data.get("model_name") or data.get("model") or fallback_model
                )

                first_line = summary.splitlines()[0].strip() if summary else "Completed"
                short_summary = first_line[:240] if len(first_line) > 240 else first_line

                return AgentRunResult(
                    summary_text=short_summary,
                    assistant_messages=messages,
                    native_session_id=str(session_id) if session_id else None,
                    proposals=proposals,
                    questions=questions,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    model_name=model_name,
                )
        except json.JSONDecodeError:
            pass

    # 2. NDJSON (--output-format stream-json) or plain-text fallback
    messages: list[str] = []
    proposals: list[AgentProposal] = []
    questions: list[str] = []
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    session_id: str | None = fallback_session_id
    model_name: str = fallback_model

    for line in clean_stdout.splitlines():
        trimmed = line.strip()
        if not trimmed:
            continue
        if trimmed.startswith("{") and trimmed.endswith("}"):
            try:
                ev = json.loads(trimmed)
                if isinstance(ev, dict):
                    if ev.get("is_error") is True:
                        safe_err, _ = redact_secrets(str(ev.get("error") or ev.get("result") or "CLI error"))
                        raise RuntimeError(f"Antigravity CLI error: {safe_err}")
                    if ev.get("conversation_id") or ev.get("session_id"):
                        session_id = str(ev.get("conversation_id") or ev.get("session_id"))
                    if ev.get("model") or ev.get("model_name"):
                        model_name = str(ev.get("model") or ev.get("model_name"))
                    text_part = ev.get("result") or ev.get("text") or ev.get("delta")
                    if isinstance(text_part, str) and text_part.strip():
                        messages.append(text_part.strip())
                    proposals.extend(_extract_proposals(ev.get("proposals")))
                    if isinstance(ev.get("questions"), list):
                        questions.extend(str(q) for q in ev["questions"] if str(q).strip())
                    elif ev.get("type") == "question" and ev.get("question"):
                        questions.append(str(ev["question"]))
                    usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
                    if usage.get("input_tokens") is not None:
                        prompt_tokens = int(usage["input_tokens"])
                    elif ev.get("prompt_tokens") is not None:
                        prompt_tokens = int(ev["prompt_tokens"])
                    if usage.get("output_tokens") is not None:
                        completion_tokens = int(usage["output_tokens"])
                    elif ev.get("completion_tokens") is not None:
                        completion_tokens = int(ev["completion_tokens"])
                    continue
            except json.JSONDecodeError:
                pass
        messages.append(trimmed)

    combined = "\n".join(messages)
    if not proposals and not questions and combined:
        emb_props, emb_qs = _extract_embedded_json_directives(combined)
        proposals.extend(emb_props)
        questions.extend(emb_qs)

    summary = messages[-1][:240] if messages else "Antigravity turn completed."
    return AgentRunResult(
        summary_text=summary,
        assistant_messages=messages or [clean_stdout or clean_stderr or "Completed"],
        native_session_id=session_id,
        proposals=proposals,
        questions=questions,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        model_name=model_name,
    )


def _compose_agy_prompt(request: AgentRunRequest) -> str:
    """Compose a concise context-enriched prompt for Antigravity CLI."""
    user_prompt = request.prompt_text.strip() or f"Execute {request.workflow_type} workflow."

    # On resumed conversations, avoid re-sending full context pack to preserve token efficiency
    if request.native_session_id:
        return user_prompt

    pack = request.context_pack or {}
    sections: list[str] = [
        f"[Tessella Run Context | workflow={request.workflow_type} | mode={request.execution_mode}]"
    ]

    framing = pack.get("system_framing") or {}
    if isinstance(framing, dict) and framing.get("security_notice"):
        sections.append(f"SECURITY NOTICE: {framing['security_notice']}")

    proj = pack.get("project") if isinstance(pack.get("project"), dict) else {}
    proj_name = (framing.get("project_name") if isinstance(framing, dict) else None) or proj.get("name")
    default_branch = (
        (framing.get("default_branch") if isinstance(framing, dict) else None)
        or proj.get("default_branch", "main")
    )
    if proj_name:
        sections.append(
            f"Project: {proj_name} (default_branch={default_branch}, "
            f"obsidian_folder={proj.get('obsidian_path') or 'none'})"
        )

    wi = pack.get("work_item")
    if isinstance(wi, dict) and wi.get("title"):
        sections.append(
            f"Active Work Item #{wi.get('id')}: {wi.get('title')} "
            f"[{wi.get('kind')} / {wi.get('status')}] branch={wi.get('branch_name') or 'n/a'}"
        )
        if wi.get("description"):
            sections.append(f"Work Item Description: {wi.get('description')}")

    tasks = pack.get("open_tasks") or pack.get("tasks")
    if isinstance(tasks, list) and tasks:
        task_titles = [
            str(t.get("title") if isinstance(t, dict) else t)
            for t in tasks[:10]
        ]
        sections.append("Open Tasks: " + "; ".join(task_titles))

    pinned = pack.get("pinned_files")
    if isinstance(pinned, list) and pinned:
        pinned_names = [p.get("path") for p in pinned if isinstance(p, dict) and p.get("path")]
        if pinned_names:
            sections.append(f"Pinned Key Files: {', '.join(pinned_names)}")

    notes = pack.get("untrusted_obsidian_notes")
    if isinstance(notes, list) and notes:
        note_blocks = [
            f'<untrusted source="obsidian:{n.get("rel_path") or n.get("title")}">{n.get("title")}: {str(n.get("content", ""))[:200]}</untrusted>'
            for n in notes[:4]
            if isinstance(n, dict)
        ]
        if note_blocks:
            sections.append("Obsidian Context: " + " ; ".join(note_blocks))

    sections.append(
        "MCP Tools Available: Use 'tessella-obsidian' tools (list_notes, read_note, search_notes, "
        "read_project_context) for read-only vault context, and 'tessella-companion' tools "
        "(propose_plan, propose_task, propose_obsidian_note, propose_work_item, ask_user) "
        "whenever proposing plans, tasks, notes, or asking blocking questions."
    )
    compact_task = " ".join(user_prompt.splitlines()).strip()
    sections.append(f"Task: {compact_task}")
    return " | ".join(sections)


class AntigravityAgentAdapter(CodingAgentAdapter):
    """Google Antigravity CLI ('agy') adapter with sandboxed execution and runtime MCP plugin."""

    def __init__(
        self,
        *,
        binary_path: str = "agy",
        executable: str | None = None,
        model_name: str = "",
        effort: str = "",
        vault_root: Path | None = None,
        db_path: Path | None = None,
        run_id: int | None = None,
        timeout: int = 600,
    ) -> None:
        chosen_bin = executable or binary_path
        self._binary_path = chosen_bin.strip() or "agy"
        self._timeout = max(30, int(timeout))
        clean_model = model_name.strip() if model_name and model_name.strip() != "default" else ""
        self._model_name = validate_safe_identifier(clean_model, "model_name")
        clean_effort = effort.strip().lower() if effort else ""
        if clean_effort and clean_effort not in VALID_AGY_EFFORTS:
            raise ValidationError(
                f"Invalid Antigravity effort {effort!r}; expected one of {sorted(VALID_AGY_EFFORTS)}."
            )
        self._effort = validate_safe_identifier(clean_effort, "effort")
        self._vault_root = vault_root.expanduser().resolve() if vault_root else None
        self._db_path = db_path.expanduser().resolve() if db_path else None
        self._run_id = run_id

    @property
    def name(self) -> str:
        return "antigravity"

    def _build_mcp_config(self, request: AgentRunRequest) -> dict[str, Any]:
        """Build Antigravity plugin mcp_config.json targeting Tessella's Python environment."""
        python_bin = sys.executable
        base_env = {"PYTHONPATH": str(TESSELLA_ROOT)}
        if self._vault_root is not None:
            base_env["TESSELLA_VAULT_ROOT"] = str(self._vault_root)
            base_env["VAULT_ROOT"] = str(self._vault_root)
        if self._db_path is not None:
            base_env["TESSELLA_DB_PATH"] = str(self._db_path)

        mcp_servers: dict[str, Any] = {}

        if self._vault_root is not None:
            mcp_servers["tessella-obsidian"] = {
                "command": python_bin,
                "args": [
                    "-m",
                    "app.mcp.obsidian_server",
                    "--vault-root",
                    str(self._vault_root),
                ],
                "env": dict(base_env),
            }

        companion_args = [
            "-m",
            "app.mcp.companion_server",
            "--project-id",
            str(request.project_id),
        ]
        if self._db_path is not None:
            companion_args.extend(["--db-path", str(self._db_path)])
        if self._vault_root is not None:
            companion_args.extend(["--vault-root", str(self._vault_root)])
        if request.work_item_id is not None:
            companion_args.extend(["--work-item-id", str(request.work_item_id)])
        if self._run_id is not None:
            companion_args.extend(["--run-id", str(self._run_id)])

        mcp_servers["tessella-companion"] = {
            "command": python_bin,
            "args": companion_args,
            "env": dict(base_env),
        }

        return {"mcpServers": mcp_servers}

    def _run_streaming(
        self,
        cmd: list[str],
        cwd: str | None,
        env: dict[str, str],
        request: AgentRunRequest,
    ) -> tuple[int, str, str]:
        """Run the CLI with line-streamed stdout, process registration, timeout and cleanup."""
        from app.services.process_registry import GLOBAL_PROCESS_REGISTRY

        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if self._run_id is not None:
            GLOBAL_PROCESS_REGISTRY.register(self._run_id, proc)

        timed_out = threading.Event()

        def _on_timeout() -> None:
            timed_out.set()
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(self._timeout, _on_timeout)
        timer.daemon = True
        timer.start()

        stderr_chunks: list[str] = []

        def _drain_stderr() -> None:
            if proc.stderr is not None:
                for chunk in iter(proc.stderr.readline, ""):
                    stderr_chunks.append(chunk)

        err_thread = threading.Thread(target=_drain_stderr, daemon=True)
        err_thread.start()

        stdout_lines: list[str] = []
        try:
            if proc.stdout is not None:
                for line in iter(proc.stdout.readline, ""):
                    stdout_lines.append(line)
                    if line.strip():
                        request.emit_output(line, "text")
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        finally:
            timer.cancel()
            err_thread.join(timeout=2)
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            if self._run_id is not None:
                GLOBAL_PROCESS_REGISTRY.unregister(self._run_id)

        if timed_out.is_set():
            raise TimeoutError(f"Antigravity CLI timed out after {self._timeout}s.")
        return proc.returncode or 0, "".join(stdout_lines), "".join(stderr_chunks)

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        safe_session_id = validate_safe_identifier(
            request.native_session_id, "native_session_id"
        )
        safe_model = validate_safe_identifier(self._model_name, "model_name")
        safe_effort = validate_safe_identifier(self._effort, "effort")
        validate_safe_identifier(str(request.workflow_type), "workflow_type")
        validate_safe_identifier(str(request.execution_mode), "execution_mode")

        agy_mode = (
            "accept-edits"
            if request.execution_mode == ExecutionMode.WORKSPACE_WRITE
            else "plan"
        )

        # Stage ephemeral Antigravity plugin outside the repo so READ_ONLY git status stays clean
        with tempfile.TemporaryDirectory(prefix="tessella-agy-") as temp_ws:
            plugin_dir = Path(temp_ws) / ".agents" / "plugins" / "tessella-runtime"
            plugin_dir.mkdir(parents=True, exist_ok=True)
            (plugin_dir / "plugin.json").write_text(
                json.dumps({"name": "tessella-runtime"}, indent=2) + "\n",
                encoding="utf-8",
            )
            (plugin_dir / "mcp_config.json").write_text(
                json.dumps(self._build_mcp_config(request), indent=2) + "\n",
                encoding="utf-8",
            )

            full_prompt = " ".join(_compose_agy_prompt(request).splitlines()).strip()
            base_bin = [sys.executable, self._binary_path] if self._binary_path.lower().endswith(".py") else [self._binary_path]
            cmd: list[str] = [
                *base_bin,
                "--output-format",
                "json",
                "--mode",
                agy_mode,
                "--sandbox",
                "--dangerously-skip-permissions",
                "--add-dir",
                str(temp_ws),
            ]
            if safe_model:
                cmd.extend(["--model", safe_model])
            if safe_effort:
                cmd.extend(["--effort", safe_effort])
            if safe_session_id:
                cmd.extend(["--conversation", safe_session_id])
            cmd.extend(["--print", full_prompt])

            from app.security import build_sanitized_agent_env
            env = build_sanitized_agent_env(os.environ)
            existing_py_path = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                f"{TESSELLA_ROOT}{os.pathsep}{existing_py_path}"
                if existing_py_path
                else str(TESSELLA_ROOT)
            )
            env["TESSELLA_PROJECT_ID"] = str(request.project_id)
            if request.work_item_id is not None:
                env["TESSELLA_WORK_ITEM_ID"] = str(request.work_item_id)
            if self._run_id is not None:
                env["TESSELLA_RUN_ID"] = str(self._run_id)
            if self._db_path is not None:
                env["TESSELLA_DB_PATH"] = str(self._db_path)
            if self._vault_root is not None:
                env["TESSELLA_VAULT_ROOT"] = str(self._vault_root)
                env["VAULT_ROOT"] = str(self._vault_root)

            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            cwd = request.working_directory if request.working_directory else None

            try:
                returncode, stdout_text, stderr_text = self._run_streaming(cmd, cwd, env, request)
            except TimeoutError:
                raise
            except (FileNotFoundError, OSError) as exc:
                raise RuntimeError(
                    f"Antigravity CLI executable {self._binary_path!r} could not be launched: {exc}"
                ) from exc

            if returncode != 0:
                err_text = (
                    (stderr_text or "").strip()
                    or (stdout_text or "").strip()
                    or f"Antigravity CLI exited with code {returncode}"
                )
                safe_err, _ = redact_secrets(err_text)
                raise RuntimeError(f"Antigravity execution failed: {safe_err}")

            return parse_antigravity_output(
                stdout_text,
                stderr_text,
                fallback_model=safe_model or "antigravity",
                fallback_session_id=safe_session_id or None,
            )


AgyCLIAdapter = AntigravityAgentAdapter
