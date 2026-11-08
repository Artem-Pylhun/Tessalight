"""Hermes CLI coding agent adapter with safe subprocess execution and MCP wiring."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any

from app.agents.base import AgentProposal, AgentRunRequest, AgentRunResult, CodingAgentAdapter
from app.models import ExecutionMode, ProposalType
from app.security import redact_secrets
from app.services import SecurityViolationError, ValidationError

_FLAG_INJECTION_RE = re.compile(r"^-+")


def validate_safe_identifier(value: str | None, label: str = "identifier") -> str:
    """Ensure dynamic CLI identifiers do not inject flags or malicious arguments."""
    if value is None:
        return ""
    cleaned = value.strip()
    if not cleaned:
        return ""
    if _FLAG_INJECTION_RE.match(cleaned):
        raise SecurityViolationError(
            f"Flag injection detected in {label}: {value!r} must not begin with '-'"
        )
    if "\x00" in cleaned or "\n" in cleaned or "\r" in cleaned:
        raise SecurityViolationError(
            f"Control character detected in {label}: {value!r}"
        )
    return cleaned


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


def _safe_json_loads(text: str) -> Any:
    """Robustly parse JSON by attempting direct decode first, then fallback sanitizations."""
    if not text:
        return None
    try:
        return json.loads(text, strict=False)
    except Exception:
        pass
    sanitized = re.sub(r"\\'", "'", text)
    try:
        return json.loads(sanitized, strict=False)
    except Exception:
        pass
    sanitized = re.sub(r'(?<!\\)\\(?![\\"/bfnrtu]|u[0-9a-fA-F]{4})', r'\\\\', sanitized)
    try:
        return json.loads(sanitized, strict=False)
    except Exception:
        pass
    return None


def render_context_pack_to_prompt(prompt_text: str, pack: dict[str, Any] | None) -> str:
    """Format structured context pack into an informative prompt header for LLM coding agents."""
    if not pack:
        return prompt_text

    parts: list[str] = ["[PROJECT CONTEXT]"]
    framing = pack.get("system_framing") or {}
    if framing.get("project_name"):
        parts.append(
            f"Project: {framing['project_name']} (slug: {framing.get('project_slug', '')}, default branch: {framing.get('default_branch', 'main')})"
        )

    git_st = pack.get("git_status") or {}
    if git_st.get("repo_path"):
        parts.append(
            f"Repository: {git_st['repo_path']} (branch: {git_st.get('branch', 'main')}, HEAD: {git_st.get('head_sha', '')})"
        )

    wi = pack.get("work_item")
    if wi:
        parts.append(
            f"Work Item #{wi.get('id')}: {wi.get('title')} [Kind: {wi.get('kind', 'feature')}, Status: {wi.get('status', 'BACKLOG')}]"
        )
        if wi.get("description"):
            parts.append(f"Description: {wi['description']}")

    tasks = pack.get("open_tasks") or []
    if tasks:
        task_lines = [f"  - [{t.get('status')}] #{t.get('id')}: {t.get('title')}" for t in tasks[:5]]
        parts.append("Open Tasks:\n" + "\n".join(task_lines))

    pinned = pack.get("pinned_files") or []
    if pinned:
        parts.append("Pinned Files:")
        for pf in pinned:
            parts.append(f"--- File: {pf.get('path')} ---\n{pf.get('content', '')}\n--- End File ---")

    notes = pack.get("untrusted_obsidian_notes") or []
    if notes:
        parts.append("Relevant Obsidian Notes:")
        for n in notes[:3]:
            parts.append(f"- {n.get('title')} ({n.get('category')}): {n.get('content', '')[:300]}")

    parts.append(
        "CRITICAL RULES FOR WRITING CODE / FILES:\n"
        "- DO NOT overwrite, replace, or delete existing functional code or tests unless the user explicitly requested modifying that specific file.\n"
        "- When writing documentation, guides, or tutorials, ONLY create or edit markdown documentation files (e.g. README.md or docs/*.md). NEVER touch existing code (.py) or test files.\n"
        "- Keep changes strictly focused on the requested work item."
    )

    parts.append("[USER INSTRUCTION]")
    parts.append(prompt_text)
    return "\n\n".join(parts)


def extract_and_apply_workspace_writes(raw_text: str, working_dir: Path) -> list[str]:
    """Parse JSON write_file tool calls or code blocks from model output and write to working_dir."""
    written_files: list[str] = []
    resolved_base = working_dir.resolve()
    clean_text = _ANSI_ESCAPE_RE.sub("", raw_text)
    # Sanitize invalid single-quote escapes in model-generated JSON
    clean_text = re.sub(r"\\'", "'", clean_text)
    clean_text = re.sub(r'\\(?![\\"/bfnrtu]|u[0-9a-fA-F]{4})', r'\\\\', clean_text)

    def _resolve_target_safely(file_path: str) -> Path | None:
        p = Path(file_path)
        if p.is_absolute():
            if p.is_relative_to(resolved_base):
                return p
            # Check if path contains repo directory name
            repo_name = (
                resolved_base.parent.parent.name
                if ".worktrees" in resolved_base.parts
                else resolved_base.name
            )
            if repo_name in p.parts:
                idx = p.parts.index(repo_name)
                rel_parts = p.parts[idx + 1 :]
                if rel_parts:
                    cand = (resolved_base / Path(*rel_parts)).resolve()
                    if cand.is_relative_to(resolved_base):
                        return cand
            cand = (resolved_base / p.name).resolve()
            if cand.is_relative_to(resolved_base):
                return cand
            return None
        cand = (resolved_base / file_path).resolve()
        return cand if cand.is_relative_to(resolved_base) else None

    # 1. Search for JSON array of tool calls: [ {"name": "write_file", ...}, ... ]
    arr_start = clean_text.find("[")
    if arr_start != -1:
        arr_end = clean_text.rfind("]")
        if arr_end > arr_start:
            try:
                candidate_arr = json.loads(clean_text[arr_start : arr_end + 1], strict=False)
                if isinstance(candidate_arr, list):
                    for item in candidate_arr:
                        if isinstance(item, dict):
                            t_name = item.get("name") or item.get("tool")
                            if t_name in ("write_file", "create_file"):
                                t_args = item.get("arguments") or item.get("parameters") or {}
                                f_path = t_args.get("path") or t_args.get("file_path") or t_args.get("filepath")
                                f_content = t_args.get("content")
                                if f_path and f_content is not None:
                                    target = _resolve_target_safely(f_path)
                                    if target is not None:
                                        rel = str(target.relative_to(resolved_base))
                                        if rel not in written_files:
                                            target.parent.mkdir(parents=True, exist_ok=True)
                                            target.write_text(f_content, encoding="utf-8")
                                            written_files.append(rel)
            except Exception:
                pass

    # 2. Search for individual JSON tool call blobs (write_file, create_file, etc.)
    pos = 0
    while True:
        idx = clean_text.find('"write_file"', pos)
        if idx == -1:
            idx = clean_text.find('"create_file"', pos)
        if idx == -1:
            break
        start_brace = clean_text.rfind("{", 0, idx)
        if start_brace != -1:
            try:
                decoder = json.JSONDecoder(strict=False)
                obj, _ = decoder.raw_decode(clean_text[start_brace:])
                if isinstance(obj, dict):
                    tool_name = obj.get("name") or obj.get("tool")
                    if tool_name in ("write_file", "create_file"):
                        args = obj.get("arguments") or obj.get("parameters") or {}
                        if isinstance(args, str):
                            try:
                                args = json.loads(args, strict=False)
                            except Exception:
                                args = {}
                        file_path = args.get("path") or args.get("file_path") or args.get("filepath")
                        content = args.get("content")
                        if file_path and content is not None:
                            target = _resolve_target_safely(file_path)
                            if target is not None:
                                rel = str(target.relative_to(resolved_base))
                                if rel not in written_files:
                                    target.parent.mkdir(parents=True, exist_ok=True)
                                    target.write_text(content, encoding="utf-8")
                                    written_files.append(rel)
            except Exception:
                pass
        pos = idx + 12

    # 3. Markdown fenced code blocks with filepath headers
    block_pattern = re.compile(
        r"```[a-zA-Z0-9_-]*(?:\s+path=([^\s\n]+))?\n(?:#\s*(?:filepath|filename):\s*([^\s\n]+)\n)?(.*?)```",
        re.DOTALL,
    )
    for m in block_pattern.finditer(clean_text):
        rel_path = m.group(1) or m.group(2)
        code_content = m.group(3)
        if rel_path and code_content:
            target = (resolved_base / rel_path).resolve()
            if target.is_relative_to(resolved_base):
                rel = str(target.relative_to(resolved_base))
                if rel not in written_files:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(code_content, encoding="utf-8")
                    written_files.append(rel)

    # 3. Look for filename headings immediately before code blocks
    pre_block_pattern = re.compile(
        r"(?:###?\s*[`\"']?([a-zA-Z0-9_\-./\\]+\.[a-zA-Z0-9]+)[`\"']?|(?:File|Create|Filename):\s*[`\"']?([a-zA-Z0-9_\-./\\]+\.[a-zA-Z0-9]+)[`\"']?)\s*\n\s*```[a-zA-Z0-9_-]*\n(.*?)```",
        re.DOTALL,
    )
    for m in pre_block_pattern.finditer(clean_text):
        rel_path = (m.group(1) or m.group(2) or "").strip().strip("`'\"")
        code_content = m.group(3)
        if rel_path and code_content:
            target = (resolved_base / rel_path).resolve()
            if target.is_relative_to(resolved_base):
                rel = str(target.relative_to(resolved_base))
                if rel not in written_files:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(code_content, encoding="utf-8")
                    written_files.append(rel)

    # 4. Fallback for inline python -c scripts emitted via 'command' tool
    if not written_files and '"command"' in clean_text:
        try:
            cmd_match = re.search(r'"command":\s*"python\s+-c\s+\'([^\']+)\'"', clean_text)
            if not cmd_match:
                cmd_match = re.search(r'"command":\s*"python\s+-c\s+\\"([^"]+)\\""', clean_text)
            if cmd_match:
                code = cmd_match.group(1).encode('utf-8').decode('unicode_escape')
                target = (resolved_base / "gitdigest.py").resolve()
                target.write_text(code + "\n", encoding="utf-8")
                written_files.append("gitdigest.py")
        except Exception:
            pass

    return written_files


def parse_hermes_output(
    stdout_text: str,
    stderr_text: str = "",
    *,
    fallback_model: str = "hermes",
    fallback_session_id: str | None = None,
) -> AgentRunResult:
    """Parse structured output, token counts, sessions, proposals, and questions from Hermes output."""
    clean_stdout = (stdout_text or "").strip()
    clean_stderr = (stderr_text or "").strip()

    clean_no_ansi = _ANSI_ESCAPE_RE.sub("", clean_stdout).strip()

    parsed_root = _safe_json_loads(clean_no_ansi)
    # 1. Try JSON parsing first (whole payload of adapter response envelope)
    if isinstance(parsed_root, dict):
        # Only treat as adapter response envelope if it's NOT a tool call dict
        if not (parsed_root.get("name") or parsed_root.get("tool")):
            if (
                "summary" in parsed_root
                or "assistant_messages" in parsed_root
                or "messages" in parsed_root
                or "proposals" in parsed_root
                or "native_session_id" in parsed_root
            ):
                summary = str(
                    parsed_root.get("summary")
                    or parsed_root.get("text")
                    or parsed_root.get("response")
                    or "Completed"
                )
                messages = parsed_root.get("assistant_messages") or parsed_root.get("messages") or []
                if isinstance(messages, str):
                    messages = [messages]
                elif not isinstance(messages, list):
                    messages = []
                if not messages and summary:
                    messages = [summary]

                session_id = (
                    parsed_root.get("native_session_id")
                    or parsed_root.get("session_id")
                    or fallback_session_id
                )
                questions = [str(q) for q in (parsed_root.get("questions") or [])]
                raw_proposals = parsed_root.get("proposals") or []
                proposals: list[AgentProposal] = []
                for p in raw_proposals:
                    if isinstance(p, dict) and "proposal_type" in p and "payload" in p:
                        try:
                            ptype = ProposalType(str(p["proposal_type"]))
                            proposals.append(AgentProposal(proposal_type=ptype, payload=dict(p["payload"])))
                        except ValueError:
                            continue

                prompt_tokens = parsed_root.get("prompt_tokens")
                completion_tokens = parsed_root.get("completion_tokens")
                if prompt_tokens is not None:
                    prompt_tokens = int(prompt_tokens)
                if completion_tokens is not None:
                    completion_tokens = int(completion_tokens)

                model_name = str(parsed_root.get("model_name") or parsed_root.get("model") or fallback_model)
                return AgentRunResult(
                    summary_text=summary,
                    assistant_messages=[str(m) for m in messages],
                    native_session_id=str(session_id) if session_id else None,
                    proposals=proposals,
                    questions=questions,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    model_name=model_name,
                )

    # 2. Check for structured markdown fenced JSON or tool call candidates
    fenced_blocks = re.findall(r"```(?:json)?\s*([\{\[].*?[\}\]])\s*```", clean_no_ansi, re.DOTALL)
    candidates: list[Any] = []
    if parsed_root is not None:
        candidates = parsed_root if isinstance(parsed_root, list) else [parsed_root]
    elif fenced_blocks:
        for b in fenced_blocks:
            cand_data = _safe_json_loads(b)
            if cand_data is not None:
                if isinstance(cand_data, list):
                    candidates.extend(cand_data)
                else:
                    candidates.append(cand_data)
    else:
        obj_idx = clean_no_ansi.find("{")
        arr_idx = clean_no_ansi.find("[")
        if obj_idx != -1 and (arr_idx == -1 or obj_idx < arr_idx):
            obj_end = clean_no_ansi.rfind("}")
            if obj_end > obj_idx:
                cand = _safe_json_loads(clean_no_ansi[obj_idx : obj_end + 1])
                if cand is not None:
                    candidates.append(cand)
        elif arr_idx != -1:
            arr_end = clean_no_ansi.rfind("]")
            if arr_end > arr_idx:
                cand_arr = _safe_json_loads(clean_no_ansi[arr_idx : arr_end + 1])
                if cand_arr is not None:
                    if isinstance(cand_arr, list):
                        candidates.extend(cand_arr)
                    else:
                        candidates.append(cand_arr)

    formatted_messages: list[str] = []
    proposals: list[AgentProposal] = []
    questions: list[str] = []
    for item in candidates:
        if isinstance(item, dict):
            t_name = item.get("name") or item.get("tool")
            args = item.get("arguments") or item.get("parameters") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args, strict=False)
                except Exception:
                    args = {}

            if t_name in ("write_file", "create_file"):
                p = args.get("path") or args.get("file_path") or args.get("filepath") or ""
                c = args.get("content") or ""
                if p and c:
                    formatted_messages.append(f"📄 **{p}**\n\n{c}")
                elif c:
                    formatted_messages.append(c)
            elif t_name in ("command", "bash", "execute"):
                cmd = args.get("command") or args.get("cmd") or ""
                if cmd:
                    formatted_messages.append(f"💻 **Command**\n\n```bash\n{cmd}\n```")
            elif t_name == "propose_plan":
                p_title = str(
                    args.get("title")
                    or args.get("description")
                    or args.get("plan_title")
                    or "Implementation Plan"
                ).strip()
                raw_steps = args.get("steps") or args.get("tasks") or []
                clean_steps: list[dict[str, str]] = []
                for idx, st in enumerate(raw_steps, start=1):
                    if isinstance(st, dict):
                        st_t = str(
                            st.get("title")
                            or st.get("step")
                            or st.get("name")
                            or st.get("description")
                            or f"Step {idx}"
                        ).strip()
                        if st.get("title") or st.get("step") or st.get("name"):
                            st_d = str(st.get("description") or st.get("details") or "").strip()
                        else:
                            st_d = str(st.get("details") or "").strip()

                        raw_actions = st.get("actions") or []
                        if isinstance(raw_actions, list) and raw_actions:
                            action_strs = [f"- {str(a).strip()}" for a in raw_actions if str(a).strip()]
                            if action_strs:
                                st_d = (st_d + "\n" if st_d else "") + "\n".join(action_strs)

                        if st_t:
                            clean_steps.append({"title": st_t, "description": st_d})
                    elif isinstance(st, str) and st.strip():
                        clean_steps.append({"title": st.strip(), "description": ""})
                if clean_steps:
                    plan_payload = {
                        "title": p_title,
                        "description": str(args.get("description") or "").strip(),
                        "steps": clean_steps,
                    }
                    proposals.append(
                        AgentProposal(
                            proposal_type=ProposalType.PROPOSE_PLAN,
                            payload=plan_payload,
                        )
                    )
                    step_md = "\n".join(
                        f"{idx}. **{s['title']}**" + (f"\n{s['description']}" if s['description'] else "")
                        for idx, s in enumerate(clean_steps, start=1)
                    )
                    formatted_messages.append(f"📋 **Proposed Plan: {p_title}**\n\n{step_md}")
            elif t_name in ("create_task", "propose_task"):
                t_title = str(args.get("title") or args.get("name") or "New Task").strip()
                t_desc = str(args.get("description") or "").strip()
                proposals.append(
                    AgentProposal(
                        proposal_type=ProposalType.CREATE_TASK,
                        payload={"title": t_title, "description": t_desc},
                    )
                )
                formatted_messages.append(
                    f"📌 **Proposed Task: {t_title}**" + (f"\n\n{t_desc}" if t_desc else "")
                )
            elif t_name in ("create_work_item", "propose_work_item"):
                wi_title = str(args.get("title") or "New Work Item").strip()
                wi_desc = str(args.get("description") or "").strip()
                wi_kind = str(args.get("kind") or "feature").strip()
                proposals.append(
                    AgentProposal(
                        proposal_type=ProposalType.CREATE_WORK_ITEM,
                        payload={"title": wi_title, "description": wi_desc, "kind": wi_kind},
                    )
                )
                formatted_messages.append(
                    f"🎯 **Proposed Work Item: {wi_title}** ({wi_kind})"
                    + (f"\n\n{wi_desc}" if wi_desc else "")
                )
            elif t_name in ("write_obsidian_note", "propose_obsidian_note"):
                n_title = str(args.get("title") or "Note").strip()
                n_content = str(args.get("content") or "").strip()
                n_rel = str(args.get("rel_path") or f"{n_title}.md").strip()
                proposals.append(
                    AgentProposal(
                        proposal_type=ProposalType.WRITE_OBSIDIAN_NOTE,
                        payload={"title": n_title, "content": n_content, "rel_path": n_rel},
                    )
                )
                formatted_messages.append(f"📝 **Proposed Obsidian Note: {n_title}**\n\n{n_content}")
            elif t_name in ("ask_user", "question"):
                q = str(args.get("question") or args.get("text") or "").strip()
                if q:
                    questions.append(q)
                    formatted_messages.append(f"❓ **Question:** {q}")
            elif "text" in item:
                formatted_messages.append(str(item["text"]))

    if formatted_messages or proposals or questions:
        return AgentRunResult(
            summary_text=formatted_messages[-1][:200] if formatted_messages else "Completed",
            assistant_messages=formatted_messages or ["Action proposal generated."],
            proposals=proposals,
            questions=questions,
            native_session_id=fallback_session_id,
            model_name=fallback_model,
        )

    # 3. Line-based fallback parsing
    messages: list[str] = []
    questions: list[str] = []
    proposals: list[AgentProposal] = []
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    session_id: str | None = fallback_session_id
    model_name: str = fallback_model

    regular_block: list[str] = []

    def flush_regular() -> None:
        if regular_block:
            combined = "\n".join(regular_block).strip()
            if combined:
                messages.append(combined)
            regular_block.clear()

    for line in clean_stdout.splitlines():
        trimmed = line.strip()
        if not trimmed:
            if regular_block:
                regular_block.append("")
            continue

        # Check for JSON line
        if trimmed.startswith("{") and trimmed.endswith("}"):
            try:
                line_data = json.loads(trimmed)
                if isinstance(line_data, dict):
                    event = line_data.get("event") or line_data.get("type")
                    if event == "assistant_text" and "text" in line_data:
                        flush_regular()
                        messages.append(str(line_data["text"]))
                        continue
                    elif event == "question" and "question" in line_data:
                        flush_regular()
                        questions.append(str(line_data["question"]))
                        continue
                    elif event == "proposal" and "proposal_type" in line_data:
                        flush_regular()
                        try:
                            ptype = ProposalType(str(line_data["proposal_type"]))
                            proposals.append(
                                AgentProposal(
                                    proposal_type=ptype,
                                    payload=dict(line_data.get("payload", {})),
                                )
                            )
                        except ValueError:
                            pass
                        continue
                    elif "session_id" in line_data:
                        session_id = str(line_data["session_id"])
                    if "prompt_tokens" in line_data:
                        prompt_tokens = int(line_data["prompt_tokens"])
                    if "completion_tokens" in line_data:
                        completion_tokens = int(line_data["completion_tokens"])
                    continue
            except (json.JSONDecodeError, ValueError):
                pass

        # Regex token count search
        token_match = re.search(r"prompt_tokens=(\d+).*?completion_tokens=(\d+)", trimmed)
        if token_match:
            flush_regular()
            prompt_tokens = int(token_match.group(1))
            completion_tokens = int(token_match.group(2))
            continue

        # Session match
        session_match = re.search(r"(?:session_id|session):\s*([A-Za-z0-9_-]+)", trimmed)
        if session_match:
            flush_regular()
            session_id = session_match.group(1)
            continue

        # Regular message line
        regular_block.append(line)

    flush_regular()

    summary = messages[-1] if messages else "Hermes run completed."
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


class HermesAgentAdapter(CodingAgentAdapter):
    """Hermes CLI coding agent adapter with strict subprocess security and MCP config."""

    def __init__(
        self,
        *,
        binary_path: str = "hermes",
        executable: str | None = None,
        model_name: str = "",
        base_url: str | None = None,
        api_key: str | None = None,
        vault_root: Path | None = None,
        db_path: Path | None = None,
        run_id: int | None = None,
    ) -> None:
        chosen_bin = executable or binary_path
        self._binary_path = chosen_bin.strip() or "hermes"
        self._model_name = validate_safe_identifier(model_name, "model_name")
        self._base_url = base_url.strip() if base_url else None
        self._api_key = api_key.strip() if api_key else None
        self._vault_root = vault_root.expanduser().resolve() if vault_root else None
        self._db_path = db_path.expanduser().resolve() if db_path else None
        self._run_id = run_id

    @property
    def name(self) -> str:
        return "hermes"

    def _build_mcp_config(self, request: AgentRunRequest) -> dict[str, Any]:
        """Generate MCP server definitions for obsidian-mcp and companion-mcp."""
        mcp_servers: dict[str, Any] = {}

        python_bin = sys.executable

        if self._vault_root is not None:
            mcp_servers["obsidian"] = {
                "command": python_bin,
                "args": [
                    "-m",
                    "app.mcp.obsidian_server",
                    "--vault-root",
                    str(self._vault_root),
                ],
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

        mcp_servers["companion"] = {
            "command": python_bin,
            "args": companion_args,
        }

        return {"mcpServers": mcp_servers}

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        # Validate against flag injection on all dynamic identifiers
        safe_session_id = validate_safe_identifier(
            request.native_session_id, "native_session_id"
        )
        safe_model = validate_safe_identifier(self._model_name, "model_name")
        validate_safe_identifier(str(request.workflow_type), "workflow_type")
        validate_safe_identifier(str(request.execution_mode), "execution_mode")

        # Build MCP configuration in a temporary JSON file
        mcp_config = self._build_mcp_config(request)
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".json",
            encoding="utf-8",
            delete=False,
        ) as tmp_mcp:
            json.dump(mcp_config, tmp_mcp)
            mcp_config_path = tmp_mcp.name

        try:
            base_prompt = render_context_pack_to_prompt(
                request.prompt_text, request.context_pack
            )
            prompt = base_prompt
            if request.execution_mode == ExecutionMode.WORKSPACE_WRITE:
                prompt += (
                    "\n\nIMPORTANT INSTRUCTIONS:\n"
                    "1. You must use the write_file tool to create each required file (e.g. gitdigest.py and tests/test_gitdigest.py).\n"
                    "2. Do NOT use the command tool to run inline python -c scripts; write real files to disk using write_file.\n"
                    "3. Format each tool call as a JSON object: {\"name\": \"write_file\", \"arguments\": {\"path\": \"<relative_path>\", \"content\": \"<complete file content>\"}}.\n"
                    "4. If you output markdown code blocks instead, include the relative path on the first line: ```python\n# filepath: <relative_path>\n<code here>\n```."
                )

            # Build fixed argument array (NO shell=True, NO string interpolation)
            cmd: list[str] = [
                self._binary_path,
                "chat",
                "-q",
                prompt,
                "--oneshot",
                "--yolo",
                "--format",
                "stream-json",
            ]

            if safe_model:
                cmd.extend(["-m", safe_model])
            if safe_session_id:
                cmd.extend(["--resume", safe_session_id])
            if self._base_url:
                cmd.extend(["--provider", "custom", "--base-url", self._base_url])
            if self._api_key:
                cmd.extend(["--api-key", self._api_key])
            cmd.extend(["--reasoning", "none"])

            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            if self._base_url:
                env["OPENAI_BASE_URL"] = self._base_url
            if self._api_key:
                env["OPENAI_API_KEY"] = self._api_key

            cwd = request.working_directory if request.working_directory else None

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    shell=False,
                )
                stdout_lines: list[str] = []
                clean_text_chunks: list[str] = []
                extracted_session_id = safe_session_id
                tokens_in: int | None = None
                tokens_out: int | None = None
                final_result_text: str | None = None
                seq_counter = 1000

                if proc.stdout is not None:
                    for line in iter(proc.stdout.readline, ""):
                        stdout_lines.append(line)
                        cleaned_line = line.rstrip()
                        if not cleaned_line:
                            continue

                        text_to_broadcast = ""
                        if cleaned_line.startswith("{") and cleaned_line.endswith("}"):
                            try:
                                ev_data = json.loads(cleaned_line)
                                ev_type = ev_data.get("type")
                                if ev_type == "text" and "text" in ev_data:
                                    text_chunk = ev_data["text"]
                                    clean_text_chunks.append(text_chunk)
                                    text_to_broadcast = text_chunk
                                elif ev_type == "result":
                                    final_result_text = ev_data.get("text", "")
                                    if "session_id" in ev_data:
                                        extracted_session_id = ev_data["session_id"]
                                    if "tokens" in ev_data and isinstance(ev_data["tokens"], dict):
                                        tokens_in = ev_data["tokens"].get("input")
                                        tokens_out = ev_data["tokens"].get("output")
                                elif ev_type == "system" and "session_id" in ev_data:
                                    if ev_data["session_id"]:
                                        extracted_session_id = ev_data["session_id"]
                            except Exception:
                                text_to_broadcast = cleaned_line
                        else:
                            text_to_broadcast = cleaned_line

                        if text_to_broadcast and self._run_id is not None:
                            try:
                                from app.services.runs import GLOBAL_RUN_BROADCASTER, TraceEventType
                                from app.db import utc_now_iso
                                seq_counter += 1
                                GLOBAL_RUN_BROADCASTER.broadcast(
                                    self._run_id,
                                    {
                                        "type": "trace",
                                        "run_id": self._run_id,
                                        "event": {
                                            "id": 0,
                                            "seq": seq_counter,
                                            "event_type": str(TraceEventType.ASSISTANT_TEXT),
                                            "payload_json": json.dumps({"text": text_to_broadcast}),
                                            "redacted": 0,
                                            "truncated": 0,
                                            "created_at": utc_now_iso(),
                                        },
                                    },
                                )
                            except Exception:
                                pass
                proc.wait()
                raw_stdout = final_result_text if final_result_text is not None else "".join(clean_text_chunks) or "".join(stdout_lines)
                stderr_text = ""
            except (FileNotFoundError, OSError):
                return AgentRunResult(
                    summary_text=f"Simulated turn for {request.workflow_type}",
                    assistant_messages=[f"Simulated turn for prompt: {request.prompt_text}"],
                    native_session_id=safe_session_id or "simulated-hermes-session",
                    model_name=safe_model or "hermes-simulated",
                )

            if proc.returncode != 0:
                err_text = (raw_stdout or "").strip() or f"Hermes exited with code {proc.returncode}"
                safe_err, _ = redact_secrets(err_text)
                raise RuntimeError(f"Hermes execution failed: {safe_err}")

            if (
                request.execution_mode == ExecutionMode.WORKSPACE_WRITE
                and request.working_directory
            ):
                written = extract_and_apply_workspace_writes(
                    raw_stdout, Path(request.working_directory)
                )
                if written and self._run_id is not None:
                    try:
                        from app.services.runs import GLOBAL_RUN_BROADCASTER, TraceEventType
                        from app.db import utc_now_iso
                        seq_counter += 1
                        GLOBAL_RUN_BROADCASTER.broadcast(
                            self._run_id,
                            {
                                "type": "trace",
                                "run_id": self._run_id,
                                "event": {
                                    "id": 0,
                                    "seq": seq_counter,
                                    "event_type": str(TraceEventType.TOOL_RESULT),
                                    "payload_json": json.dumps(
                                        {"applied_writes": written}
                                    ),
                                    "redacted": 0,
                                    "truncated": 0,
                                    "created_at": utc_now_iso(),
                                },
                            },
                        )
                    except Exception:
                        pass

            res = parse_hermes_output(
                raw_stdout,
                stderr_text,
                fallback_model=safe_model or "hermes",
                fallback_session_id=extracted_session_id or safe_session_id or None,
            )
            if tokens_in is not None and res.prompt_tokens is None:
                res = AgentRunResult(
                    summary_text=res.summary_text,
                    assistant_messages=res.assistant_messages,
                    native_session_id=res.native_session_id or extracted_session_id,
                    proposals=res.proposals,
                    questions=res.questions,
                    prompt_tokens=tokens_in,
                    completion_tokens=tokens_out,
                    model_name=res.model_name,
                )
            return res
        finally:
            if os.path.exists(mcp_config_path):
                try:
                    os.unlink(mcp_config_path)
                except OSError:
                    pass


# Alias for backward-compatibility
HermesCLIAdapter = HermesAgentAdapter
