"""Build docs/Tessella_Presentation.pptx from a condensed slide outline.

Run (python-pptx is a one-off build tool, not a project dependency):
    uv run --with python-pptx python scripts/build_presentation.py
"""

from __future__ import annotations

from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
from pptx.enum.text import PP_ALIGN
from pptx.util import Emu, Inches, Pt

OUT = Path(__file__).resolve().parent.parent / "docs" / "Tessella_Presentation.pptx"

BG = RGBColor(0x0B, 0x0D, 0x13)
PANEL = RGBColor(0x14, 0x18, 0x24)
BORDER = RGBColor(0x2A, 0x34, 0x49)
TEXT = RGBColor(0xF1, 0xF5, 0xF9)
MUTED = RGBColor(0x94, 0xA3, 0xB8)
ACCENT = RGBColor(0x38, 0xBD, 0xF8)
OK = RGBColor(0x10, 0xB9, 0x81)
WARN = RGBColor(0xF5, 0x9E, 0x0B)
PLAN = RGBColor(0x81, 0x8C, 0xF8)

W, H = Inches(13.333), Inches(7.5)


def _bg(slide) -> None:
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = BG


def _text(slide, x, y, w, h, text, size=16, color=TEXT, bold=False, font="Segoe UI", align=None):
    tb = slide.shapes.add_textbox(x, y, w, h)
    tf = tb.text_frame
    tf.word_wrap = True
    lines = text if isinstance(text, list) else [text]
    for i, line in enumerate(lines):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        run = p.add_run()
        run.text = line
        run.font.size = Pt(size)
        run.font.color.rgb = color
        run.font.bold = bold
        run.font.name = font
        if align:
            p.alignment = align
    return tb


def _header(slide, title: str, kicker: str = "") -> None:
    bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, Inches(0.12), H)
    bar.fill.solid()
    bar.fill.fore_color.rgb = ACCENT
    bar.line.fill.background()
    if kicker:
        _text(slide, Inches(0.6), Inches(0.3), Inches(12), Inches(0.4), kicker.upper(), 12, ACCENT, True)
    _text(slide, Inches(0.6), Inches(0.6), Inches(12.2), Inches(0.8), title, 30, TEXT, True)


def _bullets(slide, items, x=Inches(0.6), y=Inches(1.6), w=Inches(12.1), h=Inches(5.5), size=18):
    tb = slide.shapes.add_textbox(x, y, w, h)
    tf = tb.text_frame
    tf.word_wrap = True
    for i, item in enumerate(items):
        sub = item.startswith("  ")
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.space_after = Pt(6)
        run = p.add_run()
        run.text = ("–  " if sub else "•  ") + item.strip()
        run.font.size = Pt(size - 3 if sub else size)
        run.font.color.rgb = MUTED if sub else TEXT
        run.font.name = "Segoe UI"
        if sub:
            p.level = 1


def _box(slide, x, y, w, h, text, color=ACCENT, size=13):
    shp = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, y, w, h)
    shp.fill.solid()
    shp.fill.fore_color.rgb = PANEL
    shp.line.color.rgb = color
    shp.line.width = Pt(1.5)
    tf = shp.text_frame
    tf.word_wrap = True
    lines = text.split("\n")
    for i, line in enumerate(lines):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = PP_ALIGN.CENTER
        r = p.add_run()
        r.text = line
        r.font.size = Pt(size if i == 0 else size - 2)
        r.font.bold = i == 0
        r.font.color.rgb = TEXT if i == 0 else MUTED
        r.font.name = "Segoe UI"
    return shp


def _arrow(slide, a, b, label: str = "") -> None:
    x1 = a.left + a.width
    y1 = a.top + a.height // 2
    x2 = b.left
    y2 = b.top + b.height // 2
    if b.left < a.left + a.width and b.top > a.top:  # vertical
        x1 = a.left + a.width // 2
        y1 = a.top + a.height
        x2 = b.left + b.width // 2
        y2 = b.top
    c = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, x1, y1, x2, y2)
    c.line.color.rgb = MUTED
    c.line.width = Pt(1.5)
    c.line._get_or_add_ln().append(
        c.line._get_or_add_ln().makeelement(
            "{http://schemas.openxmlformats.org/drawingml/2006/main}tailEnd", {"type": "triangle"}
        )
    )
    if label:
        _text(slide, Emu((x1 + x2) // 2 - Inches(0.9)), Emu((y1 + y2) // 2 - Inches(0.35)),
              Inches(1.8), Inches(0.3), label, 10, MUTED, align=PP_ALIGN.CENTER)


def _table(slide, rows, col_widths, y=Inches(1.6), size=13, header=True):
    total = sum(col_widths)
    shape = slide.shapes.add_table(len(rows), len(rows[0]), Inches(0.6), y, Inches(total), Inches(0.4 * len(rows)))
    tbl = shape.table
    for ci, cw in enumerate(col_widths):
        tbl.columns[ci].width = Inches(cw)
    for ri, row in enumerate(rows):
        for ci, val in enumerate(row):
            cell = tbl.cell(ri, ci)
            cell.fill.solid()
            is_head = header and ri == 0
            cell.fill.fore_color.rgb = RGBColor(0x1E, 0x26, 0x3A) if is_head else (PANEL if ri % 2 else BG)
            tf = cell.text_frame
            tf.word_wrap = True
            tf.paragraphs[0].text = ""
            r = tf.paragraphs[0].add_run()
            r.text = val
            r.font.size = Pt(size)
            r.font.name = "Segoe UI"
            r.font.bold = is_head or (ci == 0 and not header)
            r.font.color.rgb = ACCENT if (is_head or (ci == 0 and not header)) else TEXT
    return shape


def _status(slide, items) -> None:
    """items: list of (label, kind) with kind in ok/partial/planned."""
    colors = {"ok": OK, "partial": WARN, "planned": PLAN}
    names = {"ok": "IMPLEMENTED", "partial": "PARTIAL", "planned": "PLANNED"}
    x = Inches(0.6)
    for label, kind in items:
        width = Inches(0.35 + 0.095 * (len(label) + len(names[kind])))
        shp = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, Inches(6.75), width, Inches(0.42))
        shp.fill.solid()
        shp.fill.fore_color.rgb = PANEL
        shp.line.color.rgb = colors[kind]
        tf = shp.text_frame
        p = tf.paragraphs[0]
        p.alignment = PP_ALIGN.CENTER
        r = p.add_run()
        r.text = f"{names[kind]} · {label}"
        r.font.size = Pt(11)
        r.font.bold = True
        r.font.color.rgb = colors[kind]
        r.font.name = "Segoe UI"
        x += width + Inches(0.15)


def topic(prs, kicker, title, rows, status):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    _bg(s)
    _header(s, title, kicker)
    _table(s, rows, [2.4, 9.7], size=14, header=False)
    _status(s, status)
    return s


def build() -> Path:
    prs = Presentation()
    prs.slide_width, prs.slide_height = W, H
    blank = prs.slide_layouts[6]

    # 1 Title
    s = prs.slides.add_slide(blank)
    _bg(s)
    _text(s, Inches(0.9), Inches(2.2), Inches(11.5), Inches(1.2), "Tessella", 60, TEXT, True)
    _text(s, Inches(0.9), Inches(3.3), Inches(11.5), Inches(0.8), "Local-first companion for safe coding agents", 28, ACCENT)
    _text(s, Inches(0.9), Inches(4.2), Inches(11.5), Inches(1.0),
          "Hermes CLI + Ollama  ·  Antigravity CLI  ·  Claude Code (next)  ·  Obsidian memory  ·  Human-in-the-loop",
          16, MUTED)

    # 2 Problem
    s = prs.slides.add_slide(blank)
    _bg(s)
    _header(s, "Why Tessella?", "Problem")
    _bullets(s, [
        "Returning to a project = lost context (branch, decisions, half-done work)",
        "Coding agents are powerful but risky: wrong files, scope drift, touching main",
        "Tessella = local web cockpit on 127.0.0.1:8780 that:",
        "  restores context deterministically (Git + Obsidian, 0 LLM tokens)",
        "  turns ideas into work items → plans → tasks → isolated coding runs",
        "  makes agents PROPOSE and humans DECIDE",
        "  keeps durable knowledge in Obsidian",
    ])

    # 3 Principles
    s = prs.slides.add_slide(blank)
    _bg(s)
    _header(s, "Product principles", "Foundation")
    _table(s, [
        ["Principle", "In code"],
        ["Local-first", "SQLite + local CLIs + local Ollama, no cloud required"],
        ["Cost-free", "No paid APIs, no Docker services"],
        ["Human-controlled", "Agents create proposals; deterministic Python validates & executes"],
        ["Safe by default", "Read-only unless WORKSPACE_WRITE inside an isolated worktree"],
        ["Simple", "FastAPI + Jinja2 + HTMX, plain sqlite3, stdlib-first"],
        ["Testable", "40+ pytest modules incl. adversarial & path-escape tests"],
    ], [3.2, 8.9], size=16)

    # 4 Structure
    s = prs.slides.add_slide(blank)
    _bg(s)
    _header(s, "Code structure", "Structure")
    _text(s, Inches(0.6), Inches(1.5), Inches(6.2), Inches(5.5), [
        "app/",
        "  main.py          FastAPI + security middleware",
        "  config.py        settings, $CODE_ROOT/$VAULT_ROOT",
        "  db.py schema.sql SQLite WAL, append-only triggers",
        "  agents/          CodingAgentAdapter",
        "    hermes.py      Hermes + Ollama, parsers",
        "    antigravity.py agy + ephemeral MCP plugin",
        "    noop.py        deterministic test adapter",
        "  mcp/             stdio JSON-RPC MCP servers",
        "  services/        runs, worker, approvals,",
        "                   worktrees, context_packer ...",
        "  repositories/    SQL access layer",
        "  api/  ui/        routes, Jinja2, htmx-lite, SSE",
        "tests/             pytest (temp repos + vaults)",
    ], 13, TEXT, font="Consolas")
    _bullets(s, [
        "Layered: routes → services → repositories → SQLite",
        "Agents isolated behind one adapter interface",
        "MCP servers are separate processes per run",
        "SQLite = system of record; Obsidian = curated memory",
    ], x=Inches(7.0), y=Inches(1.6), w=Inches(5.8), size=16)

    # 5 Architecture diagram
    s = prs.slides.add_slide(blank)
    _bg(s)
    _header(s, "Architecture & trust boundaries", "Architecture")
    ui = _box(s, Inches(0.6), Inches(1.7), Inches(2.8), Inches(1.4), "Local cockpit UI\nWork items · Approvals\nLive inspector (SSE)")
    core = _box(s, Inches(4.1), Inches(1.7), Inches(3.2), Inches(1.4), "Deterministic core\nRunService · Worker\nContextPacker · Approvals")
    ad = _box(s, Inches(8.0), Inches(1.7), Inches(4.7), Inches(1.4), "CodingAgentAdapter\nHermes+Ollama · agy\nClaude Code (planned)", PLAN)
    db = _box(s, Inches(0.6), Inches(4.3), Inches(2.8), Inches(1.2), "SQLite\nsystem of record", OK)
    ap = _box(s, Inches(4.1), Inches(4.3), Inches(3.2), Inches(1.2), "Human approval gate\nPENDING → APPROVED", WARN)
    wt = _box(s, Inches(8.0), Inches(4.3), Inches(2.2), Inches(1.2), "Git worktree\nper work item", OK)
    ob = _box(s, Inches(10.5), Inches(4.3), Inches(2.2), Inches(1.2), "Obsidian vault\npath-jailed", OK)
    _arrow(s, ui, core)
    _arrow(s, core, ad, "context pack")
    _arrow(s, core, db)
    _arrow(s, ad, wt)
    _text(s, Inches(0.6), Inches(5.9), Inches(12.1), Inches(0.9),
          "Everything an LLM outputs is untrusted until a human approves it. Only deterministic Python writes state, the vault, or main.",
          15, MUTED)
    _arrow(s, core, ap)

    # 6 Agent-to-agent workflow
    s = prs.slides.add_slide(blank)
    _bg(s)
    _header(s, "Agent-to-agent workflow", "How the pieces talk")
    hb = _box(s, Inches(0.6), Inches(1.8), Inches(2.3), Inches(1.3), "Human\nidea · approve · merge", WARN)
    tb = _box(s, Inches(3.6), Inches(1.8), Inches(2.8), Inches(1.3), "Tessella\norchestrator / supervisor")
    cb = _box(s, Inches(7.1), Inches(1.8), Inches(2.6), Inches(1.3), "Coding agent\nHermes / agy worker", PLAN)
    mb = _box(s, Inches(10.4), Inches(1.8), Inches(2.4), Inches(1.3), "MCP servers\nobsidian · companion", OK)
    _arrow(s, hb, tb, "request")
    _arrow(s, tb, cb, "prompt+context")
    _arrow(s, cb, mb, "tool calls")
    _bullets(s, [
        "1. Plan (READ_ONLY): agent reads vault via MCP → propose_plan → PENDING approval",
        "2. Human approves → steps become tasks",
        "3. Execute Task #N (WORKSPACE_WRITE in worktree) → streamed output, edits, questions",
        "4. ask_user pauses run → human answers → same session resumes",
        "5. Human reviews diff + tests → merge (never automatic)",
        "Agents never talk directly to each other; all handoffs flow through Tessella state + human gate",
    ], y=Inches(3.5), size=16)

    # 7 Agent architecture / loop diagram
    s = prs.slides.add_slide(blank)
    _bg(s)
    _header(s, "Agent architecture: two nested loops", "Agent Architecture")
    steps = ["Context\npack", "Reason /\nplan", "Act\n(tool call)", "Observe\nresult", "Record\ntraces", "Update\nstate"]
    prev = None
    for i, st in enumerate(steps):
        b = _box(s, Inches(0.6 + i * 2.1), Inches(1.8), Inches(1.7), Inches(1.1), st, PLAN if i in (1, 2, 3) else ACCENT, 13)
        if prev is not None:
            _arrow(s, prev, b)
        prev = b
    _text(s, Inches(2.7), Inches(3.0), Inches(6.2), Inches(0.4), "inner loop: CLI agent (ReAct with tools)", 12, PLAN)
    _bullets(s, [
        "Outer loop (ours): RunService.execute_with_adapter → pack → run → parse → traces → proposals",
        "Final run status: COMPLETED · PAUSED_ON_USER (question) · FAILED",
        "Next turn is triggered by a human answer, approval or 'Run step'",
        "State: runs, trace_events, agent_sessions (native session id), work_items, tasks",
    ], y=Inches(3.7), size=16)
    _status(s, [("outer loop & state", "ok"), ("inner loop delegated to CLI", "ok")])

    topic(prs, "MCP", "Model Context Protocol", [
        ["Server / client", "Own stdio JSON-RPC servers spawned per run; the agent CLI is the MCP client"],
        ["Tools", "obsidian-mcp (read-only): list_notes, read_note, search_notes, read_project_context\ncompanion-mcp (proposal-only): propose_plan / task / work_item / obsidian_note, ask_user"],
        ["Resources / prompts", "Not implemented: only tools/list and tools/call"],
        ["Authentication", "No network surface (stdio); project/run ids bound via CLI args. UI: Host/Origin check + HttpOnly SameSite=Strict cookie"],
    ], [("tools via agy", "ok"), ("Hermes wiring", "partial"), ("resources & prompts", "planned")])

    topic(prs, "Agent Memory", "Memory & context management", [
        ["Short-term", "Per-run context pack + CLI session resumed via native session id"],
        ["Long-term", "Obsidian vault (decisions, findings, handoffs) written only after approval; rules sync → AGENTS.md"],
        ["Episodic", "trace_events per run + append-only work_item_events (SQLite triggers) + handoff notes"],
        ["Context mgmt", "ContextPacker: 32 KB cap, secret redaction, pinned files, top vault notes, deterministic trimming"],
    ], [("all four layers", "ok"), ("semantic vault retrieval", "planned")])

    topic(prs, "Agent Planning", "Planning & replanning", [
        ["Decomposition", "PLAN workflow (read-only) → propose_plan(steps) → approved steps become tasks"],
        ["Plan-and-execute", "1-Click Implement Plan, or 'Run Step' = one task per run + auto-commit"],
        ["ReAct", "Inside the CLI agent: reasoning interleaved with tool calls"],
        ["Reflection / replan", "Reject & re-propose · failing tests → 'fix' run · review comments → new turn"],
        ["Robustness", "Markdown plan fallback parser for local models that ignore JSON tool formats"],
    ], [("decompose + execute", "ok"), ("reflection is human-triggered", "partial")])

    topic(prs, "Multi-Agent Systems", "Orchestrator-worker with a human supervisor", [
        ["Pattern", "Tessella orchestrates; adapters (Hermes, agy, Claude soon) are workers; human supervises"],
        ["Parallelism", "RunWorker with concurrency semaphore (default 2); 1 write run per work item / dir"],
        ["Handoffs", "Per-item adapter switch + Obsidian handoff notes so another agent/human can continue"],
        ["Collaboration", "Indirect through shared state (tasks, approvals, notes), no agent chat"],
    ], [("orchestrator-worker", "ok"), ("agent-reviews-agent", "planned")])

    topic(prs, "Agent Communication", "Messages & delegation", [
        ["A2A protocol", "Not used: workers are local CLIs, A2A would add network attack surface today"],
        ["Message passing", "Typed proposals, ask_user questions (→ PAUSED_ON_USER), trace events"],
        ["Delegation", "Tessella builds prompt + context pack → CodingAgentAdapter.execute(AgentRunRequest)"],
    ], [("messages & delegation", "ok"), ("A2A if remote agents appear", "planned")])

    topic(prs, "Agent Workflows", "Sequential · parallel · conditional · HITL", [
        ["Sequential", "Plan → approve → tasks → step runs → review → merge"],
        ["Parallel", "Queued worker runs independent work items side by side"],
        ["Conditional", "ask/research/plan → READ_ONLY; continue → WORKSPACE_WRITE; feature/bug/refactor → worktree; question → pause; failing tests → fix run"],
        ["Human-in-the-loop", "Every plan, task, note and merge needs a click; only a human can set DONE"],
    ], [("all four", "ok")])

    topic(prs, "Agent Runtime", "Persistence, checkpoints, retries, timeouts", [
        ["Persistence", "Everything in SQLite (WAL): runs, sessions, traces survive restarts"],
        ["Checkpoints", "Git commit per completed task step; Undo last commit / Discard dirty"],
        ["Recovery", "Startup marks stale RUNNING runs FAILED + guardrail trace; paused sessions resume"],
        ["Timeouts", "agy: run_timeout_seconds (600 s default). Hermes: not yet"],
        ["Retries", "Manual re-run of a step; no automatic retry policy yet"],
    ], [("persistence & checkpoints", "ok"), ("timeouts / retries / durable resume", "partial")])

    topic(prs, "Agent Security", "Injection, permissions, sandboxing, isolation", [
        ["Prompt injection", "Repo & notes framed as untrusted; agents can only propose → injection can't mutate state"],
        ["Tool permissions", "MCP tools read-only or proposal-only; WORKSPACE_WRITE only for coding items"],
        ["Isolation", "Worktree + branch per item; runs inside primary checkout rejected; no auto merge/push"],
        ["Sandboxing", "shell=False fixed argv, flag-injection validation, vault path jail, secret redaction"],
        ["Detection", "READ_ONLY runs: git status before/after → SecurityViolationError on change"],
    ], [("Tessella's own writes", "ok"), ("CLI agents' tools not OS-sandboxed", "partial")])

    topic(prs, "Agent Evaluation", "How we know it works", [
        ["Regression", "Large pytest suite: transitions, duplicate approvals, path escapes, flag injection, read-only violations"],
        ["Tool correctness", "Schema validation of every proposal; parser tests for messy local-model output"],
        ["Per-run outcome", "Run status, worktree test-runner pass/fail, merge result"],
        ["Success rate / trajectory", "Not measured yet; raw data (traces, approvals accepted/rejected) is stored"],
    ], [("regression testing", "ok"), ("eval dashboard per model", "planned")])

    topic(prs, "Agent Observability", "Tracing, tokens, latency, cost", [
        ["Tracing", "Ordered trace per run: CONTEXT_PACK, ASSISTANT_TEXT, PROPOSAL, TOOL_RESULT, QUESTION, GUARDRAIL, ERROR"],
        ["Live view", "Run Inspector: SSE output stream, trace timeline, prompt, workdir, cancel"],
        ["Tokens / latency", "Prompt + completion tokens and duration_ms recorded per run"],
        ["Cost", "$0 with local models; tokens kept for future paid adapters"],
        ["OpenTelemetry", "Not used (single local process); trace schema maps to spans later"],
    ], [("local tracing & metrics", "ok"), ("OTel export & charts", "planned")])

    # Task routing
    s = prs.slides.add_slide(blank)
    _bg(s)
    _header(s, "Task routing: when may files be edited?", "Safety in practice")
    _table(s, [
        ["Work item / workflow", "Mode", "Where", "Edits files?"],
        ["ask / research / plan", "READ_ONLY", "primary repo", "No (verified by git status)"],
        ["research / docs item", "READ_ONLY", "primary repo", "No (Obsidian proposals)"],
        ["feature / bug / refactor", "WORKSPACE_WRITE", ".worktrees/<item>", "Yes, worktree only"],
    ], [3.4, 2.6, 2.8, 3.3], size=15)
    _bullets(s, [
        "Prompt rules: don't overwrite existing code/tests unless asked; docs tasks touch only .md",
        "Pinned files show the model current content before editing",
        "Commit per step + Undo/Discard; human reviews diff before merge",
    ], y=Inches(4.0), size=16)

    # Hard parts
    s = prs.slides.add_slide(blank)
    _bg(s)
    _header(s, "Hard parts to implement", "Engineering")
    _bullets(s, [
        "Unreliable tool calling from local models → multi-strategy parser + Markdown plan fallback",
        "Live streaming without breaking UI → custom safeSwap preserving scroll, <details>, stream buffers",
        "Concurrency safety → 1 write run per item/dir via BEGIN IMMEDIATE + SQL checks",
        "Git worktree lifecycle → create, sync, conflicts, merge on request, archive, never destructive",
        "Exactly-once approvals → atomic PENDING claim, re-validated edits, vault SHA-256 drift check",
        "Strict but humane state machine → audit trail + multi-hop jumps; agents can't set DONE",
        "Adapter neutrality → different flags, sessions, outputs behind one interface",
    ], size=17)

    # Known gaps
    s = prs.slides.add_slide(blank)
    _bg(s)
    _header(s, "Known gaps (honest status)", "Limitations")
    _bullets(s, [
        "Hermes MCP config is generated but not yet passed to the hermes command → plans arrive via text parsing",
        "Hermes runs have no timeout yet (agy does)",
        "CLI agents run in auto-approve mode; their own tools are not OS-sandboxed",
        "  guarantees today = worktree isolation + post-run detection + human review",
        "No automatic retries and no evaluation dashboard yet",
        "MCP resources and prompts not implemented",
    ], size=18)

    # Roadmap
    s = prs.slides.add_slide(blank)
    _bg(s)
    _header(s, "Roadmap", "What's next")
    cols = [
        ("A. Claude Code adapter", PLAN, [
            "claude_code.py behind CodingAgentAdapter",
            "No schema / UI / workflow changes",
            "stream-json output, --mcp-config, --resume",
            "Permission mode from READ_ONLY / WRITE",
            "Also a reviewer agent for Hermes diffs",
        ]),
        ("B. Real-project trials", WARN, [
            "2–3 real repos end-to-end",
            "Intake → plan → steps → merge → handoff",
            "Measure plan acceptance, step success,",
            "tests-green rate, time per adapter/model",
            "Tune context budget & note selection",
        ]),
        ("C. Obsidian reuse for new projects", OK, [
            "Cross-project knowledge view",
            "Seed new projects with past decisions,",
            "conventions & pitfalls (via approval gate)",
            "Keyword/tag retrieval, then optional",
            "local embeddings via Ollama (no cloud)",
        ]),
    ]
    for i, (title, color, items) in enumerate(cols):
        x = Inches(0.6 + i * 4.2)
        b = s.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, Inches(1.6), Inches(3.9), Inches(4.6))
        b.fill.solid()
        b.fill.fore_color.rgb = PANEL
        b.line.color.rgb = color
        _text(s, x + Inches(0.2), Inches(1.75), Inches(3.5), Inches(0.5), title, 17, color, True)
        _text(s, x + Inches(0.2), Inches(2.4), Inches(3.5), Inches(3.7), ["• " + t for t in items], 14, TEXT)
    _text(s, Inches(0.6), Inches(6.45), Inches(12.1), Inches(0.5),
          "D. Hardening: Hermes MCP wiring + timeouts, retry policy, eval dashboard, optional OTel export", 14, MUTED)

    # Summary
    s = prs.slides.add_slide(blank)
    _bg(s)
    _text(s, Inches(0.9), Inches(1.8), Inches(11.5), Inches(1.0), "Agents propose. Humans decide. Python executes.", 36, TEXT, True)
    _bullets(s, [
        "Every coding change: isolated worktree, traced, undoable",
        "Obsidian becomes long-term memory that compounds across projects",
        "Adapter-neutral: local & free today, Claude Code next",
    ], x=Inches(0.9), y=Inches(3.2), w=Inches(11.5), size=20)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    prs.save(OUT)
    return OUT


if __name__ == "__main__":
    print(build())
