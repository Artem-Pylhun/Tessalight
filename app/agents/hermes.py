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
    if framing.get("security_notice"):
        parts.append(f"[SECURITY NOTICE]\n{framing['security_notice']}")
    if framing.get("project_name"):
        parts.append(
            f"Project: {framing['project_name']} (slug: {framing.get('project_slug', '')}, default branch: {framing.get('default_branch', 'main')})"
        )

    git_st = pack.get("git_status") or {}
    if git_st.get("repo_path"):
        label = "Working directory (isolated worktree)" if git_st.get("is_worktree") else "Repository"
        parts.append(
            f"{label}: {git_st['repo_path']} (branch: {git_st.get('branch', 'main')}, HEAD: {git_st.get('head_sha', '')})"
        )

    wi = pack.get("work_item")
    if wi:
        parts.append(
            f"Work Item #{wi.get('id')}: {wi.get('title')} [Kind: {wi.get('kind', 'feature')}, Status: {wi.get('status', 'BACKLOG')}]"
        )
        if wi.get("description"):
            parts.append(f"Description: {wi['description']}")

    session_mem = pack.get("session_memory")
    if session_mem:
        mem_text = session_mem.get("rolling_summary") if isinstance(session_mem, dict) else session_mem
        parts.append(f"[SESSION MEMORY]\n{mem_text}")

    tasks = pack.get("open_tasks") or []
    if tasks:
        task_lines = [f"  - [{t.get('status')}] #{t.get('id')}: {t.get('title')}" for t in tasks[:5]]
        parts.append("Open Tasks:\n" + "\n".join(task_lines))

    pinned = pack.get("pinned_files") or []
    if pinned:
        parts.append("Pinned Files:")
        for pf in pinned:
            pf_path = pf.get("path") or "file"
            parts.append(
                f'<untrusted source="repo:{pf_path}">\n{pf.get("content", "")}\n</untrusted>'
            )

    snapshots = pack.get("untrusted_file_snapshots") or []
    if snapshots:
        parts.append(
            "Current file contents (read these; edit them in place instead of rewriting them from scratch):"
        )
        for sf in snapshots:
            sf_path = sf.get("path") or "file"
            tail = "\n... [truncated]" if sf.get("truncated") else ""
            parts.append(
                f'<untrusted source="repo:{sf_path}">\n{sf.get("content", "")}{tail}\n</untrusted>'
            )

    notes = pack.get("untrusted_obsidian_notes") or []
    if notes:
        parts.append("Relevant Obsidian Notes:")
        for n in notes[:5]:
            n_src = n.get("rel_path") or n.get("title") or "note"
            parts.append(
                f'<untrusted source="obsidian:{n_src}">\n'
                f"- {n.get('title')} ({n.get('category')}): {n.get('content', '')[:400]}\n"
                f"</untrusted>"
            )

    parts.append(
        "CRITICAL RULES FOR WRITING CODE / FILES:\n"
        "- DO NOT overwrite, replace, or delete existing functional code or tests unless the user explicitly requested modifying that specific file.\n"
        "- When writing documentation, guides, or tutorials, ONLY create or edit markdown documentation files (e.g. README.md or docs/*.md). NEVER touch existing code (.py) or test files.\n"
        "- Keep changes strictly focused on the requested work item."
    )

    parts.append("[USER INSTRUCTION]")
    parts.append(prompt_text)
    return "\n\n".join(parts)


_MAX_TEXT_WRITE_BYTES = 256 * 1024
CRLF = chr(13) + chr(10)
LF = chr(10)


def _guarded_workspace_write(target: Path, base: Path, content: str) -> bool:
    """Write model-printed file content only if it is safe: inside base, no dot-dirs/dotfiles or .git,
    not a symlink, not binary-looking, within the size limit. Atomic, keeps the file's existing line endings."""
    from app.services.text_tool_calls import _atomic_write, _eol, _looks_binary

    try:
        rel_parts = target.relative_to(base).parts
    except ValueError:
        return False
    if not rel_parts or any(part.startswith(".") for part in rel_parts):
        return False
    if target.is_symlink() or (target.exists() and not target.is_file()):
        return False
    if _looks_binary(content):
        return False
    data = content.replace(CRLF, LF)
    if target.exists() and _eol(target.read_bytes()) == CRLF:
        data = data.replace(LF, CRLF)
    raw = data.encode("utf-8")
    if len(raw) > _MAX_TEXT_WRITE_BYTES:
        return False
    _atomic_write(target, raw)
    return True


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
                resolved_base.parent.name
                if "worktrees" in resolved_base.parts or ".worktrees" in resolved_base.parts
                else resolved_base.name
            )
            for idx, part in enumerate(p.parts):
                norm_part = re.sub(r"[^a-z0-9]", "", part.lower())
                norm_repo = re.sub(r"[^a-z0-9]", "", repo_name.lower())
                if part == repo_name or (norm_part and len(norm_part) >= 4 and norm_part in norm_repo):
                    rel_parts = p.parts[idx + 1 :]
                    if rel_parts:
                        cand = (resolved_base / Path(*rel_parts)).resolve()
                        if cand.is_relative_to(resolved_base):
                            return cand
            cand = (resolved_base / p.name).resolve()
            if cand.is_relative_to(resolved_base):
                return cand
            return None
        # Relative path: strip redundant leading repo-folder prefix if LLM included it (e.g. "ExpenseSplitter/split_bill.py")
        if len(p.parts) >= 2:
            first_part = p.parts[0]
            norm_first = re.sub(r"[^a-z0-9]", "", first_part.lower())
            parent_slug = resolved_base.parent.name if ("worktrees" in resolved_base.parts or ".worktrees" in resolved_base.parts) else resolved_base.name
            norm_slug = re.sub(r"[^a-z0-9]", "", parent_slug.lower())
            if (
                norm_first
                and len(norm_first) >= 4
                and (norm_first == norm_slug or norm_first in norm_slug)
                and not (resolved_base / first_part).exists()
            ):
                p = Path(*p.parts[1:])
        cand = (resolved_base / p).resolve()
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
                                            if _guarded_workspace_write(target, resolved_base, f_content):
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
                                    if _guarded_workspace_write(target, resolved_base, content):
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
                    if _guarded_workspace_write(target, resolved_base, code_content):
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
                    if _guarded_workspace_write(target, resolved_base, code_content):
                        written_files.append(rel)

    return written_files


def _extract_markdown_plan_steps(text: str) -> tuple[str, list[dict[str, str]]]:
    """Fallback extractor when a local LLM outputs a numbered/bulleted plan in Markdown instead of a JSON tool call."""
    lines = text.splitlines()
    title = "Implementation Plan"
    steps: list[dict[str, str]] = []
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if s.startswith("# ") or s.startswith("## ") or s.startswith("### "):
            candidate_title = re.sub(r"^#+\s*", "", s).strip("*` ")
            if candidate_title and len(candidate_title) < 120 and not steps:
                title = candidate_title
            continue
        m = re.match(r"^(?:Step\s+\d+[:.)\-]\s*|\d+[.)]\s+|[-*]\s+\*\*([^*]+)\*\*[:\-\s]*(.*)|[-*]\s+(.+))", s, re.IGNORECASE)
        if m:
            if m.group(1):
                st_title = m.group(1).strip()
                st_desc = (m.group(2) or "").strip()
            elif m.group(3):
                raw_item = m.group(3).strip()
                if ":" in raw_item:
                    parts = raw_item.split(":", 1)
                    st_title = parts[0].strip("*` ")
                    st_desc = parts[1].strip()
                else:
                    st_title = raw_item.strip("*` ")
                    st_desc = ""
            else:
                cleaned = re.sub(r"^(?:Step\s+\d+[:.)\-]\s*|\d+[.)]\s+)", "", s, flags=re.IGNORECASE).strip()
                if "**" in cleaned:
                    bold_m = re.match(r"^\*\*([^*]+)\*\*[:\-\s]*(.*)", cleaned)
                    if bold_m:
                        st_title = bold_m.group(1).strip()
                        st_desc = bold_m.group(2).strip()
                    else:
                        st_title = cleaned.strip("*` ")
                        st_desc = ""
                elif ":" in cleaned:
                    parts = cleaned.split(":", 1)
                    st_title = parts[0].strip("*` ")
                    st_desc = parts[1].strip()
                else:
                    st_title = cleaned.strip("*` ")
                    st_desc = ""
            if st_title and len(st_title) > 2:
                if not re.match(r"^(?:git\s+)?commit\s+and\s+push", st_title.strip(), re.IGNORECASE):
                    steps.append({"title": st_title[:160], "description": st_desc})
    return title, steps


def parse_hermes_output(
    stdout_text: str,
    stderr_text: str = "",
    *,
    fallback_model: str = "hermes",
    fallback_session_id: str | None = None,
    workflow_type: str | None = None,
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

                        if st_t and not re.match(r"^(?:git\s+)?commit\s+and\s+push", st_t, re.IGNORECASE):
                            clean_steps.append({"title": st_t, "description": st_d})
                    elif isinstance(st, str) and st.strip():
                        if not re.match(r"^(?:git\s+)?commit\s+and\s+push", st.strip(), re.IGNORECASE):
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

    # Fallback: if this was a PLAN workflow and no structured proposal was emitted, extract markdown steps
    if not proposals and str(workflow_type or "").lower() == "plan" and clean_no_ansi:
        md_title, md_steps = _extract_markdown_plan_steps(clean_no_ansi)
        if md_steps:
            proposals.append(
                AgentProposal(
                    proposal_type=ProposalType.PROPOSE_PLAN,
                    payload={
                        "title": md_title,
                        "description": "Extracted from agent plan output",
                        "steps": md_steps,
                    },
                )
            )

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
        timeout: int = 600,
        timeout_seconds: int | None = None,
        mcp_config_flag: str | None = None,
        run_token: str | None = None,
    ) -> None:
        chosen_bin = executable or binary_path
        self._binary_path = chosen_bin.strip() or "hermes"
        self._model_name = validate_safe_identifier(model_name, "model_name")
        self._base_url = base_url.strip() if base_url else None
        self._api_key = api_key.strip() if api_key else None
        self._vault_root = vault_root.expanduser().resolve() if vault_root else None
        self._db_path = db_path.expanduser().resolve() if db_path else None
        self._run_id = run_id
        resolved_timeout = timeout_seconds if timeout_seconds is not None else timeout
        self._timeout = max(1, int(resolved_timeout))
        self._mcp_config_flag = mcp_config_flag
        self._run_token = run_token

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

        # Quick pre-flight connectivity check if a local base_url is configured (e.g. Ollama)
        if self._base_url and ("localhost" in self._base_url or "127.0.0.1" in self._base_url):
            try:
                import urllib.request

                probe_url = self._base_url.rstrip("/")
                if probe_url.endswith("/v1"):
                    probe_url = probe_url[:-3]
                req = urllib.request.Request(probe_url, headers={"User-Agent": "Tessella-HealthCheck"})
                urllib.request.urlopen(req, timeout=1.5)
            except Exception as probe_err:
                raise RuntimeError(
                    f"Local LLM endpoint {self._base_url} is not reachable ({probe_err}). "
                    "Please ensure Ollama is running ('ollama serve')."
                ) from probe_err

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
            if str(request.workflow_type).lower() == "plan":
                prompt += (
                    "\n\nIMPORTANT PLAN INSTRUCTIONS:\n"
                    "Output your implementation plan as a JSON tool call:\n"
                    "{\"name\": \"propose_plan\", \"arguments\": {\"title\": \"<Plan Title>\", \"steps\": [{\"title\": \"<Step 1>\", \"description\": \"<Details>\"}, {\"title\": \"<Step 2>\", \"description\": \"<Details>\"}]}}\n"
                    "Or list numbered steps clearly (1. **Step Title**: description).\n"
                    "Focus strictly on code, validation, and unit test steps. Do NOT include 'commit and push' steps (Tessella manages Git commits and merges automatically)."
                )
            elif request.execution_mode == ExecutionMode.WORKSPACE_WRITE:
                prompt += (
                    "\n\nIMPORTANT INSTRUCTIONS:\n"
                    "1. You must use the write_file tool to create or update each required file.\n"
                    "2. Do NOT use the command tool to run inline python -c scripts; write real files to disk using write_file.\n"
                    "3. Format each tool call as a JSON object: {\"name\": \"write_file\", \"arguments\": {\"path\": \"<relative_path>\", \"content\": \"<complete file content>\"}}.\n"
                    "4. Use paths relative to the repository root (e.g. \"split_bill.py\" or \"tests/test_split_bill.py\"). Do NOT prefix paths with the repository folder name.\n"
                    "5. If you output markdown code blocks instead, include the relative path on the first line: ```python\n# filepath: <relative_path>\n<code here>\n```."
                )

            # Windows .cmd/.bat launchers truncate arguments at the first newline
            # (and drop every flag after it) and mishandle quotes and cmd metacharacters,
            # so neutralize the prompt for them.
            if self._binary_path.lower().endswith((".cmd", ".bat")):
                prompt = " ".join(prompt.split()).replace('"', "'")
                for _ch in "%^&|<>":
                    prompt = prompt.replace(_ch, " ")

            # Build fixed argument array (NO shell=True, NO string interpolation)
            base_bin = (
                [sys.executable, self._binary_path]
                if self._binary_path.lower().endswith(".py")
                else [self._binary_path]
            )
            cmd: list[str] = [
                *base_bin,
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
            if self._mcp_config_flag:
                cmd.extend([self._mcp_config_flag, mcp_config_path])
            cmd.extend(["--reasoning", "none"])

            from app.security import build_sanitized_agent_env
            env = build_sanitized_agent_env(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            env["TESSELLA_MCP_CONFIG_PATH"] = mcp_config_path
            # Hermes has no per-run MCP CLI flag; its config.yaml `mcp_servers:` entries
            # (see hermes_mcp_servers_template) resolve ${TESSELLA_*} from this process env.
            env["TESSELLA_PROJECT_ID"] = str(request.project_id)
            if request.work_item_id is not None:
                env["TESSELLA_WORK_ITEM_ID"] = str(request.work_item_id)
            if self._run_id is not None:
                env["TESSELLA_RUN_ID"] = str(self._run_id)
            if self._db_path is not None:
                env["TESSELLA_DB_PATH"] = str(self._db_path)
            if self._vault_root is not None:
                env["TESSELLA_VAULT_ROOT"] = str(self._vault_root)
            env["MCP_CONFIG_PATH"] = mcp_config_path
            if self._run_token:
                env["TESSELLA_RUN_TOKEN"] = self._run_token
            if self._base_url:
                env["OPENAI_BASE_URL"] = self._base_url
            if self._api_key:
                env["OPENAI_API_KEY"] = self._api_key
                env["HERMES_API_KEY"] = self._api_key

            cwd = request.working_directory if request.working_directory else None
            timed_out = False

            def _run_hermes_subprocess(run_cmd: list[str]) -> tuple[int, str, str | None, int | None, int | None, str | None]:
                nonlocal timed_out
                timed_out = False
                proc = subprocess.Popen(
                    run_cmd,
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
                import threading
                from app.services.process_registry import GLOBAL_PROCESS_REGISTRY
                if self._run_id is not None:
                    GLOBAL_PROCESS_REGISTRY.register(self._run_id, proc)

                def _kill_on_timeout() -> None:
                    nonlocal timed_out
                    timed_out = True
                    try:
                        proc.kill()
                    except OSError:
                        pass

                timer = threading.Timer(self._timeout, _kill_on_timeout)
                timer.daemon = True
                timer.start()
                stdout_lines: list[str] = []
                clean_text_chunks: list[str] = []
                extracted_session_id: str | None = safe_session_id
                tokens_in: int | None = None
                tokens_out: int | None = None
                final_result_text: str | None = None
                extracted_error: str | None = None

                try:
                    if proc.stdout is not None:
                        for line in iter(proc.stdout.readline, ""):
                            stdout_lines.append(line)
                            cleaned_line = line.rstrip()
                            if not cleaned_line:
                                continue

                            text_to_broadcast = ""
                            is_stream_delta = False
                            if cleaned_line.startswith("{") and cleaned_line.endswith("}"):
                                try:
                                    ev_data = json.loads(cleaned_line)
                                    ev_type = ev_data.get("type")
                                    if ev_type == "text" and "text" in ev_data:
                                        text_chunk = ev_data["text"]
                                        clean_text_chunks.append(text_chunk)
                                        text_to_broadcast = text_chunk
                                        is_stream_delta = True
                                    elif ev_type in ("tool_call", "tool_use"):
                                        t_name = ev_data.get("name") or ev_data.get("tool") or "tool"
                                        text_to_broadcast = f"\n🔧 [Tool Call: {t_name}]\n"
                                        is_stream_delta = True
                                    elif ev_type == "result":
                                        final_result_text = ev_data.get("text", "")
                                        if "error" in ev_data and ev_data["error"]:
                                            extracted_error = str(ev_data["error"])
                                        if "session_id" in ev_data:
                                            extracted_session_id = ev_data["session_id"]
                                        if "tokens" in ev_data and isinstance(ev_data["tokens"], dict):
                                            tokens_in = ev_data["tokens"].get("input")
                                            tokens_out = ev_data["tokens"].get("output")
                                    elif ev_type == "error":
                                        err_val = ev_data.get("error") or ev_data.get("message")
                                        if err_val:
                                            extracted_error = str(err_val)
                                    elif ev_type == "system" and "session_id" in ev_data:
                                        if ev_data["session_id"]:
                                            extracted_session_id = ev_data["session_id"]
                                except Exception:
                                    text_to_broadcast = cleaned_line + "\n"
                                    is_stream_delta = True
                            else:
                                text_to_broadcast = cleaned_line + "\n"
                                is_stream_delta = True
                                if "error" in cleaned_line.lower() and not extracted_error:
                                    extracted_error = cleaned_line

                            if text_to_broadcast:
                                request.emit_output(text_to_broadcast, "tool" if "Tool Call" in text_to_broadcast else "text")
                    proc.wait(timeout=max(1, self._timeout))
                finally:
                    timer.cancel()
                    if self._run_id is not None:
                        GLOBAL_PROCESS_REGISTRY.unregister(self._run_id)
                if timed_out:
                    raise TimeoutError(f"Hermes execution timed out after {self._timeout}s")
                out_str = (
                    final_result_text
                    if (final_result_text and final_result_text.strip())
                    else "".join(clean_text_chunks) or "".join(stdout_lines)
                )
                return proc.returncode, out_str, extracted_session_id, tokens_in, tokens_out, extracted_error

            try:
                returncode, raw_stdout, extracted_session_id, tokens_in, tokens_out, extracted_error = _run_hermes_subprocess(cmd)

                # Automatic recovery if --resume failed (e.g. model mismatch or session invalid)
                if returncode != 0 and safe_session_id and "--resume" in cmd:
                    combined_err = f"{extracted_error or ''} {raw_stdout or ''}".lower()
                    is_resume_failure = (
                        returncode == 2
                        or "resume" in combined_err
                        or "model differs" in combined_err
                        or "session policy" in combined_err
                        or "session" in combined_err
                    )
                    if is_resume_failure:
                        request.emit_output(
                            f"\n⚠️ [Hermes] Resuming session {safe_session_id} failed ({extracted_error or 'code 2'}). "
                            f"Automatically falling back to a clean session...\n",
                            "text",
                        )
                        fallback_cmd = [
                            arg
                            for idx, arg in enumerate(cmd)
                            if not (arg == "--resume" or (idx > 0 and cmd[idx - 1] == "--resume"))
                        ]
                        returncode, raw_stdout, extracted_session_id, tokens_in, tokens_out, extracted_error = _run_hermes_subprocess(fallback_cmd)

                if (
                    returncode != 0
                    and self._mcp_config_flag
                    and (
                        self._mcp_config_flag in (raw_stdout or "")
                        or "unrecognized arguments" in (raw_stdout or "").lower()
                        or "no such option" in (raw_stdout or "").lower()
                    )
                ):
                    fallback_cmd = [
                        arg
                        for arg in cmd
                        if arg not in (self._mcp_config_flag, mcp_config_path)
                    ]
                    returncode, raw_stdout, extracted_session_id, tokens_in, tokens_out, extracted_error = _run_hermes_subprocess(fallback_cmd)
                stderr_text = ""
            except TimeoutError:
                raise
            except (FileNotFoundError, OSError):
                return AgentRunResult(
                    summary_text=f"Simulated turn for {request.workflow_type}",
                    assistant_messages=[f"Simulated turn for prompt: {request.prompt_text}"],
                    native_session_id=safe_session_id or "simulated-hermes-session",
                    model_name=safe_model or "hermes-simulated",
                )

            if returncode != 0:
                err_text = (
                    extracted_error
                    or (raw_stdout or "").strip()
                    or f"Hermes exited with code {returncode}"
                )
                safe_err, _ = redact_secrets(err_text)
                if "connection error" in safe_err.lower():
                    endpoint_hint = f" at {self._base_url}" if self._base_url else ""
                    safe_err = f"{safe_err} (Could not connect to LLM provider{endpoint_hint}. Ensure Ollama or your LLM server is running: 'ollama serve')"
                raise RuntimeError(f"Hermes execution failed: {safe_err}")

            if (
                request.execution_mode == ExecutionMode.WORKSPACE_WRITE
                and request.working_directory
            ):
                written = extract_and_apply_workspace_writes(
                    raw_stdout, Path(request.working_directory)
                )
                if written:
                    request.emit_output(
                        "\n[TOOL_RESULT] Wrote files: " + ", ".join(written) + "\n", "tool"
                    )

            res = parse_hermes_output(
                raw_stdout,
                stderr_text,
                fallback_model=safe_model or "hermes",
                fallback_session_id=extracted_session_id or safe_session_id or None,
                workflow_type=str(request.workflow_type),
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


def hermes_mcp_servers_template() -> dict[str, Any]:
    """`mcp_servers:` block for Hermes config.yaml (one-time setup; Hermes has no per-run MCP flag).

    Hermes expands ``${VAR}`` from the process environment, and HermesAgentAdapter exports
    the per-run TESSELLA_* variables, so a single static registration serves every run.
    obsidian is read-only (path-jailed); companion can only create proposals.
    """
    python_bin = sys.executable
    return {
        "obsidian": {
            "command": python_bin,
            "args": ["-m", "app.mcp.obsidian_server", "--vault-root", "${TESSELLA_VAULT_ROOT}"],
        },
        "companion": {
            "command": python_bin,
            "args": ["-m", "app.mcp.companion_server"],
            "env": {
                "TESSELLA_PROJECT_ID": "${TESSELLA_PROJECT_ID}",
                "TESSELLA_WORK_ITEM_ID": "${TESSELLA_WORK_ITEM_ID}",
                "TESSELLA_RUN_ID": "${TESSELLA_RUN_ID}",
                "TESSELLA_DB_PATH": "${TESSELLA_DB_PATH}",
                "TESSELLA_VAULT_ROOT": "${TESSELLA_VAULT_ROOT}",
                "TESSELLA_RUN_TOKEN": "${TESSELLA_RUN_TOKEN}",
            },
        },
    }


if __name__ == "__main__":  # pragma: no cover - prints the config.yaml snippet
    print("mcp_servers: " + json.dumps(hermes_mcp_servers_template(), indent=2))
